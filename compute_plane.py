"""CPU compute nodes control plane. Isolated from legacy background-job workers."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from collections import Counter, OrderedDict
import base64
import hashlib
import json
import logging
import math
import os
import re

import httpx
from anyio import CancelScope
import secrets
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse

import main_impl as core
from compute_catalog import (CATALOG, BUILTIN_CATALOG, MAX_CATALOG_MODELS,
                             apply_custom_catalog, validate_model_entry)
from compute_hf_catalog import lookup_gguf_models
from compute_worker_diagnostics import describe as describe_worker_diagnostic, validate as validate_worker_diagnostic
from compute_placement import models_for_node
from compute_scheduler import auto_candidates as select_auto_candidates, service_estimate, workload_key, observed_remaining, estimate_tokens, measured_service, predicted_remaining
from compute_setup import compose_text, env_text, validate_setup
from worker.concurrency_calibration import evaluate as evaluate_concurrency, TTL as CALIBRATION_TTL, BUDGET as CALIBRATION_BUDGET, TOKENS as CALIBRATION_TOKENS, ROUNDS as CALIBRATION_ROUNDS

router = APIRouter()


def require_admin_write(request: Request, _admin=Depends(core.verify_admin)) -> None:
    # Blocks cross-origin forms using cached HTTP Basic credentials.
    if request.headers.get("x-simpleai-admin-action") != "1":
        raise HTTPException(403, "Missing admin action header")
    origin = request.headers.get("origin")
    if origin:
        from urllib.parse import urlsplit
        if urlsplit(origin).netloc != request.url.netloc:
            raise HTTPException(403, "Origin mismatch")

_connections: dict[str, "NodeConnection"] = {}
_registry_lock = asyncio.Lock()
_retiring_connections: set[asyncio.Task] = set()
# One proxy event-loop process is the supported coordinator topology for v1.
# Reserve before dispatch: heartbeat telemetry is too stale to prevent races.
_reservation_lock = threading.Lock()
_reservations: dict[str, str] = {}
# The proxy owns every reservation. At most one extra lease is granted to
# a negotiated worker, and only after its current request reports started.
_prefetch_reservations: dict[str, str] = {}
# New protocol leases are separate from legacy and maintenance reservations.
_parallel_reservations: dict[str, dict[str, str]] = {}
_parallel_pending: dict[str, tuple[str, str]] = {}


def _node_reserved(node):
    return (node in _reservations or node in _prefetch_reservations
            or bool(_parallel_reservations.get(node)) or node in _parallel_pending)


UPDATE_DRAIN_SECONDS = 900


def _worker_draining(conn):
    return getattr(conn, "update_drain_until", 0) > time.time()


def admission_mode():
    config=getattr(core,"config_data",{})
    value=config.get("compute_admission_mode","shadow") if isinstance(config,dict) else "off"
    return value if value in ("off","shadow","enforce") else "off"


def concurrency_mode():
    # Read the proxy's durable config snapshot, never a worker environment
    # variable or database I/O in the admission lock.
    config=getattr(core,"config_data",{})
    value=config.get("compute_concurrency_mode","auto") if isinstance(config,dict) else "off"
    return "auto" if value=="auto" else "off"


def _calibrated_models(conn, now):
    if (getattr(conn,"auto_concurrency",False) and conn.calibration
            and conn.calibration.get("approved") and now<conn.calibration_until):
        return set(conn.calibration["models"]) & conn.worker_calibrated_models
    return set()


def _effective_parallel_slots(conn, now):
    if concurrency_mode()!="auto" or not getattr(conn,"concurrency_capable",False):
        return 1
    if getattr(conn,"auto_concurrency",False) and len(_calibrated_models(conn,now))!=2:
        return 1
    return conn.parallel_slots


def _parallel_ready(conn, model, now):
    return (_effective_parallel_slots(conn,now)>1
            and now - conn.last_telemetry_at <= 30
            and model in conn.parallel_ready_models
            and (not getattr(conn,"auto_concurrency",False) or model in _calibrated_models(conn,now)))

_started_reservations: dict[str, tuple[Any, str]] = {}
_queue_waiters: OrderedDict[str, tuple[frozenset[str], float, float]] = OrderedDict()
_queue_counts = Counter()
# Bounded by admitted leases, not by requests received or user payloads.
_lease_predictions: dict[str, dict] = {}
_MAX_QUEUE = 256
_installed = False
_release_watch_task: asyncio.Task | None = None
_smart_preload_task: asyncio.Task | None = None
_smart_preload_demand: dict[str, float] = {}
_smart_preload_attempts: dict[str, float] = {}
_calibration_attempts: dict[str, float] = {}
_calibration_task: asyncio.Task | None = None
_latest_worker_release = ""
_release_last_checked = 0

_release_last_success = 0
_release_last_error = ""
_release_source = "ghcr_multiarch"


async def _fetch_worker_release() -> str | None:
    """Verify both actual published architectures from the fixed GHCR channel."""
    global _release_last_error
    from compute_worker_release import fetch_revision, ReleaseMetadataError
    try:
        revision=await fetch_revision()
        _release_last_error=""
        return revision
    except ReleaseMetadataError as exc:
        _release_last_error=str(exc)
    except httpx.HTTPStatusError as exc:
        _release_last_error="registry_http_"+str(exc.response.status_code)
    except (httpx.HTTPError, asyncio.TimeoutError, ValueError, TypeError):
        _release_last_error="registry_unavailable"
    return None


async def _send_release_notice(conn: "NodeConnection") -> None:
    """Send only a release advisory, never a shell or Docker command."""
    sha = _latest_worker_release
    if not conn.update_capable or not sha or conn.last_update_notice == sha:
        return
    # An already updated worker doesn't need repeated update notices on each
    # transient reconnect. Older clients without the build hint still receive
    # the advisory exactly as before.
    if getattr(conn, "build_revision", "") == sha:
        conn.last_update_notice = sha
        return
    await conn.send({"type": "update_available", "revision": sha})
    conn.last_update_notice = sha
    _event(conn.node_id, "update_offered")


async def _check_worker_release_once() -> str | None:
    """Broadcast newly published versions, with reconnect replay."""
    global _latest_worker_release, _release_last_checked, _release_last_success
    release = await _fetch_worker_release()
    _release_last_checked = int(time.time())
    if not release:
        return None
    _latest_worker_release = release
    _release_last_success = _release_last_checked
    # Retry a failed advisory on every successful poll, even if unchanged.
    for conn in list(_connections.values()):
        try:
            await _send_release_notice(conn)
        except Exception:
            pass
    return release


async def _release_watch_loop() -> None:
    """Poll actual GHCR metadata; host timers remain the fallback."""
    try:
        await asyncio.sleep(30)
        while True:
            try:
                await _check_worker_release_once()
            except Exception:
                # An unexpected metadata/DB error must never stop the watcher
                # permanently or interfere with live inference.
                pass
            await asyncio.sleep(120 if _release_last_error else 300)
    except asyncio.CancelledError:
        raise


async def _start_worker_release_watch() -> None:
    global _release_watch_task
    if _release_watch_task is None or _release_watch_task.done():
        _release_watch_task = asyncio.create_task(_release_watch_loop())


async def _stop_worker_release_watch() -> None:
    global _release_watch_task
    if _release_watch_task:
        _release_watch_task.cancel()
        await asyncio.gather(_release_watch_task, return_exceptions=True)
    _release_watch_task = None


def _wait_timeout() -> float:
    config=getattr(core,"config_data",{})
    configured=config.get("compute_queue_wait_seconds") if isinstance(config,dict) else None
    if type(configured) is int and 0<=configured<=600:
        return float(configured)
    # Backward compatible explicit environment override; no setup required.
    try:
        value = float(os.environ.get("AIPROXY_COMPUTE_QUEUE_WAIT_SECONDS", "300"))
    except ValueError:
        return 300.0
    return value if math.isfinite(value) and 0 <= value <= 600 else 300.0


class ComputeQueueError(HTTPException):
    """No request was sent. The configured fallback path remains safe."""
    def __init__(self, reason: str, status_code: int = 503):
        self.reason = reason
        super().__init__(status_code, "Compute queue " + reason.replace("_", " "),
                         headers={"Retry-After": "1"})


def candidate_pool(endpoints, index):
    """Combine contiguous equivalent compute replicas, not cloud/model tiers."""
    first = endpoints[index]
    pool = [first]
    for e in endpoints[index+1:]:
        if e.get("api_mode") != "compute_worker" or e.get("model") != first.get("model"):
            break
        pool.append(e)
    return pool


def _warm_now(conn, endpoint, now):
    if now-conn.last_telemetry_at>30:
        return False
    model=endpoint.get("model")
    if getattr(conn,"runtime_capable",False):
        return model in getattr(conn,"resident_models",())
    return isinstance(model,str) and model==getattr(conn,"legacy_ready_model",None)


_RESOURCE_FAILURES=frozenset({"ram_available","ram_limit","backend_out_of_memory"})
_WORKER_FAILURES=_RESOURCE_FAILURES|frozenset({"llama_crashed","llama_not_ready","backend_load_failed",
    "backend_unsupported","backend_chat_template_error","llama_http_error","worker_busy",
    "disk_limit","disk_full","checksum_mismatch","download_failed","timeout","unknown_error",
    "invalid_inference","policy_rejected","runtime_not_ready","prefetch_expired",
    "backend_transport_error","backend_timeout","backend_http_client_error","backend_http_server_error",
    "backend_internal_error","prepare_failed","worker_internal_error","transport_error",
    "download_forbidden","download_not_found"})


def _safe_ram_admission(raw):
    result={}
    if not isinstance(raw,dict):
        return result
    for mid in CATALOG:
        row=raw.get(mid)
        if not isinstance(row,dict) or row.get("state") not in ("warm","cold","evict","blocked"):
            continue
        evictions,cost,required=(row.get(k) for k in ("evictions","eviction_cost_ms","required_bytes"))
        if (type(evictions) is int and 0<=evictions<=4 and type(cost) is int
                and 0<=cost<=14_400_000 and type(required) is int and 0<required<=2**50):
            result[mid]={"state":row["state"],"evictions":evictions,
                         "eviction_cost_ms":cost,"required_bytes":required}
            estimate=row.get("load_estimate_ms")
            if type(estimate) is int and 0<=estimate<=3_600_000:
                result[mid]["load_estimate_ms"]=estimate
    return result


def _safe_memory_accounting(raw):
    if not isinstance(raw,dict):
        return {}
    return {k:raw[k] for k in ("limit_bytes","host_available_bytes","cgroup_used_bytes",
                              "clean_file_cache_bytes","effective_available_bytes","reserved_bytes",
                              "resident_file_bytes","safety_margin_bytes")
            if type(raw.get(k)) is int and 0<=raw[k]<=2**50}


def _ram_plan(conn,model,now):
    if getattr(conn,"reliability_capable",False) and now-conn.last_telemetry_at<=30:
        return getattr(conn,"ram_admission",{}).get(model,{})
    return {}


def _worker_failure(conn,model,code,now):
    # This is a health hint, never a proof that a dispatched request is safe
    # to replay. It affects subsequent scheduling decisions only.
    if conn.closed or _connections.get(conn.node_id) is not conn or model not in CATALOG:
        return
    for mid,entry in list(conn.model_failures.items()):
        if mid not in CATALOG or now-entry[2]>=300:
            conn.model_failures.pop(mid,None)
    old=conn.model_failures.get(model)
    count=min(6,old[1]+1) if old and now-old[2]<300 else 1
    base=5 if code in _RESOURCE_FAILURES else 2
    delay=min(60 if code in _WORKER_FAILURES-{"unknown_error","worker_busy"} else 10,
              base*2**(count-1))
    conn.model_failures[model]=(now+delay,count,now,code)
    if code in _RESOURCE_FAILURES:
        # Stop cold-load storms across different models, but leave warm
        # models on this worker eligible if their own cooldown has expired.
        conn.ram_cooldown_until=max(conn.ram_cooldown_until,now+min(delay,15))


def _worker_blocked(conn,endpoint,now):
    model=endpoint.get("model")
    failure=getattr(conn,"model_failures",{}).get(model)
    if failure and now<failure[0]:
        return "cooldown"
    if _warm_now(conn,endpoint,now):
        return None
    if now<getattr(conn,"ram_cooldown_until",0.):
        return "ram_cooldown"
    if _ram_plan(conn,model,now).get("state")=="blocked":
        return "ram_admission"
    return None


def _lease_remaining(node,conn,now,*,observed=False, include_prepared=False):
    """Estimate only a known active sequential lease, never maintenance or
    stale sessions. Parallel/pending/unknown work is deliberately uncertain."""
    if (_parallel_reservations.get(node) or node in _parallel_pending
            or now-conn.last_telemetry_at>30):
        return None
    token=_reservations.get(node)
    item=_lease_predictions.get(token)
    if (item is None or item["conn"] is not conn or item["started"] is None
            or (not observed and not include_prepared and node in _prefetch_reservations)):
        return None
    age=max(0,now-item["started"])
    if observed:
        return observed_remaining(conn.service_history.get(item["key"],()),age,now)
    return predicted_remaining(getattr(conn,"service_history",{}).get(item["key"],()),age,now,item["estimate"])


def _note_lease(node,token,conn,key,estimate,prefetched):
    _lease_predictions[token]={"node":node,"conn":conn,
        "key":key,"estimate":estimate,"started":None,
        "prefetched":prefetched,"parallel":False}


def _observe_lease_completion(token,now):
    with _reservation_lock:
        item=_lease_predictions.get(token)
        if item is None or item["started"] is None or item["parallel"]:
            return
        conn=item["conn"]
        if conn.closed or _connections.get(item["node"]) is not conn:
            return
        seconds=now-item["started"]
        if not .001<=seconds<=3600:
            return
        rows=conn.service_history
        key=item["key"]
        rows.setdefault(key,[]).append((now,seconds))
        rows[key]=rows[key][-32:]
        rows.move_to_end(key)
        while len(rows)>128:
            rows.popitem(last=False)


async def _reserve_pool(candidates, *, timeout=None, disconnected=None, allow_prefetch=True, inference=False, payload=None):
    """One bounded FIFO across compatible pools; prefer idle over prefetch.

    No worker payloads are copied to the scheduler. Waiters hold only node IDs
    and a deadline; the caller owns the HTTP request. One monotonic deadline
    covers admission and prefetched waiting. Polling is bounded and does not
    access the database. A reservation is tied to the exact WSS connection.
    """
    timeout = _wait_timeout() if timeout is None else timeout
    token = uuid.uuid4().hex
    enqueued_at = time.monotonic()
    deadline = enqueued_at + max(0, timeout)
    ids = frozenset(e["node_id"] for e in candidates)
    # Serialize the request size once outside the scheduler lock. Only bounded
    # numeric estimates are consulted by the polling loop.
    profiles={}
    if inference and payload is not None:
        tokens=estimate_tokens(payload)
        for e in candidates:
            profiles[e["node_id"]]={warm:(
                workload_key(e.get("model"),payload,warm,tokens=tokens),
                service_estimate(e,payload,warm=warm,tokens=tokens))
                for warm in (False,True)}
    def cost(e,c,now):
        warm=_warm_now(c,e,now)
        estimates=profiles[e["node_id"]]
        key,baseline=estimates[warm]
        actual=measured_service(getattr(c,"service_history",{}).get(key,()),now)
        if actual is not None:
            return actual
        measured=_ram_plan(c,e.get("model"),now).get("load_estimate_ms")
        if not warm and measured is not None and estimates[True][1] is not None:
            return estimates[True][1]+measured/1000
        return baseline
    with _reservation_lock:
        if len(_queue_waiters) >= _MAX_QUEUE:
            _queue_counts["full"] += 1
            raise ComputeQueueError("full",429)
        _queue_waiters[token] = (ids,deadline,enqueued_at)
        _queue_counts["enqueued"] += 1
    first_pass = True
    admission_observed=False
    ram_observed=False
    cooldown_observed=False
    try:
        while True:
            if disconnected is not None and await disconnected():
                raise asyncio.CancelledError
            now = time.monotonic()
            with _reservation_lock:
                # Earlier requests only contend for workers they can use.
                if now>=deadline and (not first_pass or timeout>0):
                    _queue_counts["timed_out"]+=1
                    if admission_observed:
                        _queue_counts["admission_shadow_timed_out"]+=1
                    raise ComputeQueueError("wait_timeout")
                first_pass = False
                earlier = set()
                for tid,(eligible,expires,_) in _queue_waiters.items():
                    if tid == token:
                        break
                    if expires >= now:
                        earlier.update(eligible)
                online = [(e,_connections.get(e["node_id"])) for e in candidates]
                online = [(e,c) for e,c in online if c is not None and not c.closed]
                # Preserve FIFO and idle-first admission. Prefer warm models
                # among idle replicas; rank prefetch by estimated completion
                # time only when all required measurements are available.
                if inference and payload is not None:
                    def rank(entry):
                        e,c=entry
                        seconds=cost(e,c,now)
                        plan=_ram_plan(c,e.get("model"),now)
                        # Prefer an already resident model, then avoid
                        # evictions if there is another compatible replica.
                        return (not _warm_now(c,e,now),
                                (seconds+plan.get("eviction_cost_ms",0)/1000
                                 if seconds is not None else float("inf")),
                                plan.get("evictions",0))
                    online.sort(key=rank)
                phases=("idle","parallel","prefetch") if allow_prefetch else ("idle","parallel")
                preferred_prefetch=None
                # A warm prefetch may beat a cold idle worker by a wide margin.
                # Only reorder this request's choices (never bypass FIFO).
                if inference and payload is not None and allow_prefetch:
                    idle=[(e,c) for e,c in online if e["node_id"] not in earlier
                          and not _node_reserved(e["node_id"]) and not _worker_blocked(c,e,now)
                          and not _worker_draining(c)
                          and not (c.maintenance_busy and now-c.last_telemetry_at<=30)]
                    if idle and all(not _warm_now(c,e,now) for e,c in idle):
                        costs=[cost(e,c,now) for e,c in idle]
                        if all(v is not None for v in costs):
                            warm_choices=[]
                            for e,c in online:
                                node=e["node_id"]
                                rem=_lease_remaining(node,c,now)
                                seconds=cost(e,c,now)
                                started=_started_reservations.get(_reservations.get(node))
                                if (node not in earlier and c.prefetch_capable and _warm_now(c,e,now)
                                        and not _worker_draining(c)
                                        and not _worker_blocked(c,e,now)
                                        and rem is not None and seconds is not None and started
                                        and started[0] is c
                                        and (started[1]==e["model"] or c.runtime_capable)
                                        and rem+2<deadline-now and rem+seconds+5<min(costs)*.8):
                                    warm_choices.append((rem+seconds,node))
                            if warm_choices:
                                preferred_prefetch=min(warm_choices)[1]
                                phases=("preferred_prefetch","idle","parallel","prefetch")
                for phase in phases:
                    prefetch = phase in ("prefetch","preferred_prefetch")
                    ranked=online
                    if prefetch and inference and payload is not None:
                        def pending_rank(entry):
                            e,c=entry
                            rem=_lease_remaining(e["node_id"],c,now)
                            seconds=cost(e,c,now)
                            return (rem+seconds if rem is not None and seconds is not None else float("inf"),
                                    not _warm_now(c,e,now))
                        ranked=sorted(online,key=pending_rank)
                    for e,conn in ranked:
                        node=e["node_id"]
                        if (node in earlier or _worker_draining(conn)
                                or (phase=="preferred_prefetch" and node!=preferred_prefetch)):
                            continue
                        if inference and _worker_blocked(conn,e,now):
                            continue
                        if (inference and phase=="idle" and conn.maintenance_busy
                                and now-conn.last_telemetry_at<=30):
                            continue
                        current=_reservations.get(node)
                        active=_parallel_reservations.get(node, {})
                        model=e.get("model")
                        warm=inference and _parallel_ready(conn,model,now)
                        if phase == "idle":
                            if _node_reserved(node):
                                continue
                            if warm:
                                _parallel_reservations[node]={token:model}
                            else:
                                _reservations[node]=token
                        elif phase == "parallel":
                            if (not warm or not active or current is not None
                                    or node in _parallel_pending
                                    or node in _prefetch_reservations
                                    or len(active)>=conn.parallel_slots
                                    or model in active.values()
                                    or not all(_started_reservations.get(t,(None,))[0] is conn for t in active)):
                                continue
                            active[token]=model
                        elif active:
                            if (not warm or now>=deadline or node in _parallel_pending
                                    or current is not None or node in _prefetch_reservations
                                    or not all(_started_reservations.get(t,(None,))[0] is conn for t in active)):
                                continue
                            _parallel_pending[node]=(token,model)
                        else:
                            # Legacy one-active / one-pending protocol.
                            started=_started_reservations.get(current)
                            cross_ready=(conn.runtime_capable and
                                         now-conn.last_telemetry_at<=30 and
                                         model in conn.resident_models)
                            if (not conn.prefetch_capable or now>=deadline or
                                    node in _prefetch_reservations or node in _parallel_pending
                                    or started is None or started[0] is not conn or
                                    (started[1]!=model and not cross_ready)):
                                continue
                            # Unknown or overdue active work stays in the global queue.
                            if inference and getattr(conn,"prepared_capable",False):
                                remaining=_lease_remaining(node,conn,now)
                                if remaining is None or remaining+2>=deadline-now:
                                    continue
                            _prefetch_reservations[node]=token
                        _queue_counts["assigned"]+=1
                        if prefetch:
                            _queue_counts["prefetched"]+=1
                        if inference and payload is not None:
                            resident=_warm_now(conn,e,now)
                            key,_=profiles[node][resident]
                            _note_lease(node,token,conn,key,cost(e,conn,now),prefetch)
                            _lease_predictions[token]["global_queue_ms"]=(now-enqueued_at)*1000
                            _lease_predictions[token]["enqueued_at"]=enqueued_at
                            _queue_counts["warm_assigned" if resident else "cold_assigned"]+=1
                        if admission_observed:
                            _queue_counts["admission_shadow_admitted"]+=1
                        return e,token,conn,prefetch,deadline
                if inference:
                    blockers={_worker_blocked(c,e,now) for e,c in online}
                    if "ram_admission" in blockers and not ram_observed:
                        ram_observed=True
                        _queue_counts["ram_admission_wait"]+=1
                    if blockers.intersection({"cooldown","ram_cooldown"}) and not cooldown_observed:
                        cooldown_observed=True
                        _queue_counts["worker_cooldown_wait"]+=1
                if not online:
                    _queue_counts["offline"]+=1
                    raise ComputeQueueError("no_online_worker")
                # Shadow by default: remaining service time is statistical,
                # not a promise. Only explicit enforce mode may reject.
                if inference and payload is not None and not admission_observed and timeout>=5 and deadline-now>=2 and admission_mode()!="off":
                    residuals=[_lease_remaining(e["node_id"],c,now,observed=True)
                               for e,c in online]
                    if (residuals and all(v is not None for v in residuals)
                            and min(residuals)>max(2*(deadline-now),10)):
                        admission_observed=True
                        _queue_counts["admission_would_reject"]+=1
                        if admission_mode()=="enforce":
                            _queue_counts["admission_rejected"]+=1
                            raise ComputeQueueError("predicted_wait_exceeded")
                if now>=deadline:
                    _queue_counts["timed_out"]+=1
                    if admission_observed:
                        _queue_counts["admission_shadow_timed_out"]+=1
                    raise ComputeQueueError("wait_timeout")
            await asyncio.sleep(min(.05,max(0,deadline-time.monotonic())))
    except asyncio.CancelledError:
        with _reservation_lock:
            _queue_counts["cancelled_waiting"]+=1
        raise
    finally:
        with _reservation_lock:
            _queue_waiters.pop(token,None)


def _reserve_relocation(pool, source_node, source_conn, source_token, payload,
                        deadline, visibility, free_pool_scope=False):
    """Provisional destination lease, never a second execution grant.

    Only an idle, freshly observed warm replica with a material estimated
    gain is considered. Older compatible global waiters keep their priority.
    The original admission deadline survives handoff.
    """
    now=time.monotonic()
    if deadline-now<5 or source_conn.closed:
        return None
    plausible=[e for e in pool if e["node_id"]!=source_node
               and (c:=_connections.get(e["node_id"])) is not None
               and not c.closed and not _worker_draining(c)
               and not _node_reserved(e["node_id"]) and _warm_now(c,e,now)]
    if not plausible:
        return None
    eligible=[]
    for e in plausible:
        row=_record(e["node_id"])
        if (not row or row["revoked"] or (visibility=="private" and not row["allow_private"])
                or core.provider_cooldown_remaining(e)>0
                or (free_pool_scope and core.provider_cooldown_remaining(e,scope=core.FREE_POOL_UNAVAILABLE_SCOPE)>0)
                or core.provider_preflight_skip_reason(payload,e)):
            continue
        eligible.append(e)
    with _reservation_lock:
        now=time.monotonic()
        old=_lease_predictions.get(source_token)
        if (deadline-now<5 or old is None or old["conn"] is not source_conn
                or _connections.get(source_node) is not source_conn
                or _prefetch_reservations.get(source_node)!=source_token
                or source_token in _started_reservations):
            return None
        remaining=_lease_remaining(source_node,source_conn,now,include_prepared=True)
        if remaining is None:
            remaining=_lease_remaining(source_node,source_conn,now,observed=True)
        if remaining is None or old["estimate"] is None:
            return None
        current=remaining+old["estimate"]
        older=set()
        age=old.get("enqueued_at",now)
        for nodes,expires,enqueued in _queue_waiters.values():
            if expires>now and enqueued<=age:
                older.update(nodes)
        choices=[]
        for e in eligible:
            node=e["node_id"]
            c=_connections.get(node)
            if (node in older or c is None or c.closed or _worker_draining(c) or _node_reserved(node)
                    or c.maintenance_busy or not _warm_now(c,e,now) or _worker_blocked(c,e,now)):
                continue
            key=workload_key(e["model"],payload,True)
            seconds=measured_service(c.service_history.get(key,()),now)
            if seconds is None:
                seconds=service_estimate(e,payload,warm=True)
            if seconds is not None and current-(seconds+2)>=max(5.,current*.20):
                choices.append((seconds,node,e,c))
        if not choices:
            return None
        seconds,node,e,c=min(choices,key=lambda item:(item[0],item[1]))
        token=uuid.uuid4().hex
        _reservations[node]=token
        _note_lease(node,token,c,workload_key(e["model"],payload,True),seconds,False)
        _lease_predictions[token]["global_queue_ms"]=(now-age)*1000
        _lease_predictions[token]["enqueued_at"]=age
        _queue_counts["prepared_retract_requested"]+=1
        return e,token,c,False,deadline


def _release(node_id: str, token: str) -> None:
    with _reservation_lock:
        _lease_predictions.pop(token,None)
        _started_reservations.pop(token,None)
        active=_parallel_reservations.get(node_id)
        if active is not None and token in active:
            active.pop(token)
            if not active:
                _parallel_reservations.pop(node_id,None)
            return
        pending=_parallel_pending.get(node_id)
        if pending is not None and pending[0]==token:
            _parallel_pending.pop(node_id,None)
            return
        if _reservations.get(node_id) == token:
            following=_prefetch_reservations.pop(node_id,None)
            if following is None:
                _reservations.pop(node_id,None)
            else:
                _reservations[node_id]=following
        elif _prefetch_reservations.get(node_id)==token:
            _prefetch_reservations.pop(node_id,None)


def queue_status():
    with _reservation_lock:
        now=time.monotonic()
        return {"mode":"global","waiting":len(_queue_waiters),"capacity":_MAX_QUEUE,
                "wait_seconds":_wait_timeout(),"reserved":len(_reservations)+sum(map(len,_parallel_reservations.values())),
                "prefetch_reserved":len(_prefetch_reservations)+len(_parallel_pending),
                "oldest_wait_seconds":round(max((now-t for _,_,t in _queue_waiters.values()),default=0),2),
                "prefetch_capable_workers":sum(c.prefetch_capable and not c.closed for c in list(_connections.values())),
                "prepared_capable_workers":sum(getattr(c,"prepared_capable",False) and not c.closed for c in list(_connections.values())),
                "counts":dict(_queue_counts),
                "concurrency_mode":concurrency_mode(),
                "admission_mode":admission_mode(),
                "nodes":[{"node_id":node,"reserved":int(node in _reservations)+len(_parallel_reservations.get(node,{})),
                          "prefetch_reserved":int(node in _prefetch_reservations or node in _parallel_pending),
                          "prefetch_capable":conn.prefetch_capable,
                          "prepared_capable":getattr(conn,"prepared_capable",False),
                          "concurrent_slots":_effective_parallel_slots(conn,time.monotonic())}
                         for node,conn in list(_connections.items())[:250] if not conn.closed]}


@contextmanager
def _db():
    db = sqlite3.connect(str(core.DB_PATH), timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=15000")
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _setup() -> None:
    with _db() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS ComputeEnrollments (
            token_hash TEXT PRIMARY KEY, expires INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS ComputeInstallPlans (
            token_hash TEXT PRIMARY KEY,
            settings_json TEXT NOT NULL,
            expires INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS ComputeNodes (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, secret_hash TEXT NOT NULL,
            allow_private INTEGER NOT NULL DEFAULT 0, revoked INTEGER NOT NULL DEFAULT 0,
            hardware_json TEXT NOT NULL DEFAULT '{}', models_json TEXT NOT NULL DEFAULT '{}',
            last_seen INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS ComputeOperations (
            id TEXT PRIMARY KEY, node_id TEXT NOT NULL, action TEXT NOT NULL,
            status TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS ComputePolicy (
            id INTEGER PRIMARY KEY CHECK(id=1),
            revision INTEGER NOT NULL,
            models_json TEXT NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS ComputeSettings (
            id INTEGER PRIMARY KEY CHECK(id=1),
            placement_mode TEXT NOT NULL DEFAULT 'manual'
        );
        CREATE TABLE IF NOT EXISTS ComputeCustomModels (
            id TEXT PRIMARY KEY,
            definition_json TEXT NOT NULL,
            added_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS ComputeEvents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            node_id TEXT NOT NULL,
            event TEXT NOT NULL,
            model TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT '',
            detail TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL,
            occurred_at INTEGER,
            diagnostic_seq INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_compute_events_node
            ON ComputeEvents(node_id, id DESC);
        CREATE TABLE IF NOT EXISTS ComputeInferenceAttempts (
            id TEXT PRIMARY KEY, request_id TEXT NOT NULL,
            node_id TEXT NOT NULL, model TEXT NOT NULL,
            started_at REAL NOT NULL, finished_at REAL,
            outcome TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
            first_byte_ms REAL, first_output_ms REAL, elapsed_ms REAL
        );
        CREATE INDEX IF NOT EXISTS idx_compute_inference_started
            ON ComputeInferenceAttempts(started_at);
        CREATE INDEX IF NOT EXISTS idx_compute_inference_node
            ON ComputeInferenceAttempts(node_id, started_at);
        CREATE INDEX IF NOT EXISTS idx_compute_inference_request
            ON ComputeInferenceAttempts(request_id);
        """)
        node_cols = {row["name"] for row in db.execute("PRAGMA table_info(ComputeNodes)")}
        if "update_drain_until" not in node_cols:
            db.execute("ALTER TABLE ComputeNodes ADD COLUMN update_drain_until INTEGER NOT NULL DEFAULT 0")
        if "update_drain_lease" not in node_cols:
            db.execute("ALTER TABLE ComputeNodes ADD COLUMN update_drain_lease TEXT NOT NULL DEFAULT ''")
        # Preserve the worker's original timestamp separately from proxy receipt.
        # Old rows remain unknown rather than falsely being labelled as real-time.
        event_cols = {row["name"] for row in db.execute("PRAGMA table_info(ComputeEvents)")}
        if "occurred_at" not in event_cols:
            db.execute("ALTER TABLE ComputeEvents ADD COLUMN occurred_at INTEGER")
        if "diagnostic_seq" not in event_cols:
            db.execute("ALTER TABLE ComputeEvents ADD COLUMN diagnostic_seq INTEGER")
        attempt_cols={row["name"] for row in db.execute("PRAGMA table_info(ComputeInferenceAttempts)")}
        if "phases_json" not in attempt_cols:
            db.execute("ALTER TABLE ComputeInferenceAttempts ADD COLUMN phases_json TEXT NOT NULL DEFAULT '{}'")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_compute_diag_seq "
                   "ON ComputeEvents(node_id, diagnostic_seq) "
                   "WHERE diagnostic_seq IS NOT NULL")
        db.execute("INSERT OR IGNORE INTO ComputePolicy(id,revision,models_json,updated_at) VALUES(1,1,'[]',?)", (int(time.time()),))
        db.execute("INSERT OR IGNORE INTO ComputeSettings(id,placement_mode) VALUES(1,'manual')")
        # Keep the module's imported shared dict alive. Restarting the proxy
        # rebuilds the same catalog from durable DB records, not Python source.
        rows = db.execute("SELECT id, definition_json FROM ComputeCustomModels").fetchall()
        custom = {row["id"]: json.loads(row["definition_json"]) for row in rows}
        apply_custom_catalog(custom)




# Only server-authored event types and structured, bounded fields are persisted.
# Never include WSS message bodies, API keys, model prompts, outputs, host
# file paths or worker-supplied free-form strings in this audit stream.
_EVENT_TYPES = frozenset({
    "enrolled", "connected", "disconnected", "policy_sent", "model_test",
    "model_loaded", "model_unloaded", "operation_started", "operation_succeeded",
    "operation_failed", "private_access_enabled", "private_access_disabled",
    "revoked", "removed", "worker_diagnostic", "update_offered",
    "connection_replaced", "concurrency_calibration", "renamed",
})
_MODEL_STATES = frozenset({"untested", "testing", "supported", "unsupported", "error"})


def _event(node_id: str, event: str, *, model: str = "",
           status: str = "", detail: str = "", occurred_at: int | None = None,
           diagnostic_seq: int | None = None) -> None:
    """Compact per-node lifecycle/audit history; no heartbeat flood."""
    if event not in _EVENT_TYPES:
        raise ValueError("Unrecognized compute event")
    clean_model = model if model in CATALOG else ""
    clean_status = status if status in _MODEL_STATES or status in ("ok", "failed", "info", "warning") else ""
    # Details are only generated by the proxy from constant labels / integers.
    # Validated diagnostic records can include several bounded numeric fields.
    # Keep the older limit for other event types.
    detail_limit = 512 if event == "worker_diagnostic" else 120
    clean_detail = detail[:detail_limit] if isinstance(detail, str) else ""
    if event != "worker_diagnostic" or type(diagnostic_seq) is not int or not 1 <= diagnostic_seq < 2**53:
        diagnostic_seq = None
    now = int(time.time())
    # Validate the timestamp before storing it; never trust arbitrary worker clocks.
    if type(occurred_at) is not int or not now - 7 * 86400 <= occurred_at <= now + 600:
        occurred_at = None
    _setup()
    with _db() as db:
        # Removed workers must never resurrect zombie audit records when a
        # pending async operation completes or a heartbeat races with delete.
        if not db.execute("SELECT 1 FROM ComputeNodes WHERE id=?", (node_id,)).fetchone():
            return
        db.execute(
            "INSERT OR IGNORE INTO ComputeEvents"
            "(node_id,event,model,status,detail,created_at,occurred_at,diagnostic_seq) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (node_id, event, clean_model, clean_status, clean_detail, now,
             occurred_at if occurred_at is not None else now, diagnostic_seq),
        )
        # Avoid unlimited audit DB growth or retaining ancient worker metadata.
        db.execute("DELETE FROM ComputeEvents WHERE created_at < ?",
                   (int(time.time()) - 30 * 86400,))
        db.execute(
            "DELETE FROM ComputeEvents WHERE node_id=? AND id NOT IN "
            "(SELECT id FROM ComputeEvents WHERE node_id=? ORDER BY id DESC LIMIT 1000)",
            (node_id, node_id),
        )


def _telemetry_events(node_id: str, previous: dict[str, Any], current: dict[str, Any]) -> None:
    """Log meaningful model transitions only, never recurring heartbeats."""
    old_tests = previous.get("capabilities")
    new_tests = current.get("capabilities")
    if not isinstance(old_tests, dict):
        old_tests = {}
    if not isinstance(new_tests, dict):
        new_tests = {}
    for mid in CATALOG:
        entry = new_tests.get(mid)
        if not isinstance(entry, dict):
            continue
        state = entry.get("status")
        former = old_tests.get(mid)
        previous_state = former.get("status") if isinstance(former, dict) else None
        if state in _MODEL_STATES and state != previous_state:
            _event(node_id, "model_test", model=mid, status=state)
    former_model = previous.get("active") if previous.get("ready") else None
    current_model = current.get("active") if current.get("ready") else None
    if current_model != former_model:
        if former_model in CATALOG:
            _event(node_id, "model_unloaded", model=former_model)
        if current_model in CATALOG:
            _event(node_id, "model_loaded", model=current_model)


def _model_policy(*, initialize: bool = True) -> dict[str, Any]:
    """One global admin-maintained model target list for every remote worker."""
    if initialize:
        _setup()
    with _db() as db:
        row = db.execute("SELECT revision,models_json FROM ComputePolicy WHERE id=1").fetchone()
    selected = json.loads(row["models_json"]) if row else []
    if not isinstance(selected, list):
        selected = []
    return {"type": "policy", "revision": int(row["revision"]) if row else 1,
            "models": [mid for mid in selected if isinstance(mid, str) and mid in CATALOG],
            # The full catalog is safe metadata, NOT a command to run an
            # arbitrary remote binary or download URL. Worker revalidates it.
            "catalog": {mid: dict(info) for mid, info in CATALOG.items()}}


def _placement_mode(*, initialize: bool = True) -> str:
    if initialize:
        _setup()
    with _db() as db:
        row = db.execute("SELECT placement_mode FROM ComputeSettings WHERE id=1").fetchone()
    return row["placement_mode"] if row and row["placement_mode"] in ("manual", "auto") else "manual"


def _node_policy(node_id: str, global_policy: dict[str, Any] | None = None) -> dict[str, Any]:
    policy = dict(global_policy if global_policy is not None else _model_policy())
    if _placement_mode() != "auto":
        return policy
    row = _record(node_id)
    if not row:
        return policy
    try:
        hardware = json.loads(row["hardware_json"])
        state = json.loads(row["models_json"])
    except (TypeError, ValueError):
        return policy
    if isinstance(hardware, dict) and isinstance(state, dict):
        policy["models"] = models_for_node(policy["models"], CATALOG, hardware, state)
    return policy


async def _send_node_policy(conn: "NodeConnection") -> None:
    if conn.catalog_capable:
        policy = _node_policy(conn.node_id)
    else:
        # Keep pre-upgrade workers operating on their bundled models while
        # the host auto-updater rolls out the new catalog protocol.
        legacy = _model_policy()
        legacy["models"] = [mid for mid in legacy["models"] if mid in BUILTIN_CATALOG]
        policy = _node_policy(conn.node_id, legacy)
        policy.pop("catalog", None)
    signature = (policy["revision"], tuple(policy["models"]),
                 hashlib.sha256(json.dumps(policy.get("catalog", {}), sort_keys=True).encode()).hexdigest())
    if signature == conn.last_policy_signature:
        return
    if policy["revision"] <= 1 and not policy["models"]:
        return
    await conn.send(policy)
    conn.last_policy_signature = signature
    _event(conn.node_id, "policy_sent", detail=(
        f"revision={policy['revision']} models={len(policy['models'])}"
    ))


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _record(node_id: str) -> dict[str, Any] | None:
    _setup()
    with _db() as db:
        row = db.execute("SELECT * FROM ComputeNodes WHERE id = ?", (node_id,)).fetchone()
    return dict(row) if row else None


def _nonnegative_int(value: Any) -> int:
    """Treat telemetry from untrusted machines as untrusted input."""
    if isinstance(value, bool):
        return 0
    try:
        return max(0, min(int(value), 2**63 - 1))
    except (TypeError, ValueError, OverflowError):
        return 0


_HOST_UPDATE_RESULTS = frozenset({
    "unknown", "checking", "up_to_date", "updated", "updated_unverified", "deferred",
    "blocked", "rolled_back", "failed",
})
_HOST_UPDATE_ERRORS = frozenset({
    "none", "registry_unavailable", "release_invalid",
    "health_check_failed", "rollback_failed", "config_invalid", "drain_unavailable", "drain_timeout", "inference_unverified", "inference_check_failed",
})
_HOST_UPDATE_SOURCES = frozenset({"proxy", "scheduled_or_manual", "host"})
_WSS_DISCONNECT_CODES = frozenset({
    "none", "clean_close", "server_restart", "transport_error",
    "timeout", "unknown_error", "heartbeat_failed", "diagnostics_failed",
    "ping_timeout", "dns_error", "tls_error", "handshake_rejected",
    "server_error", "protocol_rejected", "server_overloaded",
})


def _safe_worker_network(raw: object) -> dict[str, Any] | None:
    """Only bounded, typed network telemetry; never expose raw errors or URLs."""
    if not isinstance(raw, dict):
        return None
    now = int(time.time()) + 3600
    def timestamp(key: str):
        value = raw.get(key)
        return value if type(value) is int and 0 <= value <= now else 0
    attempts = raw.get("reconnect_count")
    rtt = raw.get("ping_rtt_ms")
    code = raw.get("last_disconnect_code")
    return {
        "connected_since": timestamp("connected_since"),
        "last_disconnect_at": timestamp("last_disconnect_at"),
        "reconnect_count": attempts if type(attempts) is int and
                                   0 <= attempts <= 100_000_000 else 0,
        "ping_rtt_ms": rtt if type(rtt) is int and 1 <= rtt <= 300_000 else None,
        "last_disconnect_code": code if isinstance(code, str) and
                                     code in _WSS_DISCONNECT_CODES else "unknown_error",
    }


def _safe_host_updater(raw: object) -> dict[str, Any] | None:
    """Client-visible allowlist; reject fabricated strings and invalid timestamps."""
    if not isinstance(raw, dict) or raw.get("schema") != 1:
        return None
    if not isinstance(raw.get("last_result"), str) or raw["last_result"] not in _HOST_UPDATE_RESULTS:
        return None
    if not isinstance(raw.get("last_error"), str) or raw["last_error"] not in _HOST_UPDATE_ERRORS:
        return None
    if not isinstance(raw.get("last_source"), str) or raw["last_source"] not in _HOST_UPDATE_SOURCES:
        return None
    if type(raw.get("listener_active")) is not bool or type(raw.get("timer_enabled")) is not bool:
        return None
    now = int(time.time()) + 3600
    stamps = {}
    for key in ("reported_at", "last_check_at", "last_success_at", "last_failure_at"):
        value = raw.get(key)
        if type(value) is not int or not 0 <= value <= now:
            return None
        stamps[key] = value
    revision = raw.get("implementation_revision")
    return {"schema": 1, "implementation_revision": revision if type(revision) is int and 1 <= revision <= 999999 else 1,
            **stamps,
            "self_update_enabled": raw.get("self_update_enabled") is True,
            "self_update_state": raw.get("self_update_state") if raw.get("self_update_state") in ("current", "installed", "download_failed", "rejected", "rolled_back", "deferred") else "not_configured",
            "bootstrap_revision": raw.get("bootstrap_revision") if type(raw.get("bootstrap_revision")) is int and 0 <= raw["bootstrap_revision"] <= 999999 else 0,
            "bootstrap_state": raw.get("bootstrap_state") if raw.get("bootstrap_state") in ("current", "installed", "rolled_back") else "unknown",
            "last_result": raw["last_result"],
            "last_error": raw["last_error"],
            "last_source": raw["last_source"],
            "listener_active": raw["listener_active"],
            "timer_enabled": raw["timer_enabled"]}


def _safe_residency(models):
    """Bounded, typed telemetry; never accept ports or arbitrary worker text."""
    maximum=models.get("max_loaded_models")
    maximum=maximum if type(maximum) is int and 1<=maximum<=4 else 1
    protocol=type(models.get("runtime_protocol")) is int and models["runtime_protocol"]==1
    raw=models.get("loaded_models")
    if not protocol or not isinstance(raw,list) or len(raw)>maximum:
        mid=models.get("active")
        rows=[{"model":mid,"ready":True}] if isinstance(mid,str) and mid in CATALOG and models.get("ready") is True else []
        return 1,rows,{}
    rows=[]
    seen=set()
    for entry in raw:
        if not isinstance(entry,dict):
            continue
        mid=entry.get("model")
        if not isinstance(mid,str) or mid not in CATALOG or mid in seen or entry.get("ready") is not True:
            continue
        seen.add(mid)
        row={"model":mid,"ready":True}
        for key in ("reserved_bytes","rss_bytes","hits"):
            v=entry.get(key)
            if type(v) is int and 0<=v<=2**50:
                row[key]=v
        seconds=entry.get("load_seconds")
        if type(seconds) in (int,float) and 0<=seconds<=86400 and math.isfinite(seconds):
            row["load_seconds"]=round(seconds,3)
        rows.append(row)
    counts=models.get("runtime_counts")
    counts={k:v for k,v in counts.items() if k in ("loads","hits","evictions")
            and type(v) is int and 0<=v<=2**50} if isinstance(counts,dict) else {}
    return maximum,rows,counts


def _public_node(row: dict[str, Any]) -> dict[str, Any]:
    try:
        hardware = json.loads(row["hardware_json"])
        models = json.loads(row["models_json"])
    except (TypeError, ValueError):
        hardware, models = {}, {}
    if not isinstance(hardware, dict):
        hardware = {}
    if not isinstance(models, dict):
        models = {}
    hardware = dict(hardware)
    if hardware.get("cpu_profile") not in ("optimized", "baseline"):
        hardware["cpu_profile"] = "unknown"
    if hardware.get("installation_mode") not in ("compose", "managed_linux"):
        hardware["installation_mode"] = "unknown"
    for key in ("cpus", "memory_limit_bytes", "memory_available_bytes", "disk_free_bytes", "disk_total_bytes"):
        hardware[key] = _nonnegative_int(hardware.get(key))
    models = dict(models)
    installed = models.get("installed")
    models["installed"] = [mid for mid in installed if isinstance(mid, str) and mid in CATALOG] if isinstance(installed, list) else []
    capabilities = models.get("capabilities")
    safe_capabilities = {}
    if isinstance(capabilities, dict):
        for mid, state in capabilities.items():
            if mid not in CATALOG or not isinstance(state, dict):
                continue
            status_name = state.get("status")
            if status_name not in ("untested", "testing", "supported", "unsupported", "error"):
                status_name = "untested"
            safe_capabilities[mid] = {
                "status": status_name, "reason": str(state.get("reason") or "")[:240],
                "tested_at": _nonnegative_int(state.get("tested_at")),
                "test_seconds": max(0.0, min(float(state.get("test_seconds") or 0), 86400.0))
                    if isinstance(state.get("test_seconds"), (int, float)) else 0.0,
            }
            benchmark = state.get("benchmark", {})
            if isinstance(benchmark, dict):
                safe_bench = {}
                for name in ("prompt_tps", "generation_tps", "load_seconds", "wall_seconds"):
                    v = benchmark.get(name)
                    if (isinstance(v, (int, float)) and not isinstance(v, bool)
                            and math.isfinite(v) and 0 <= v <= 1_000_000):
                        safe_bench[name] = round(float(v), 3)
                safe_capabilities[mid]["benchmark"] = safe_bench
    models["capabilities"] = safe_capabilities
    maximum,residents,counts=_safe_residency(models)
    models["max_loaded_models"]=maximum
    models["loaded_models"]=residents
    models["runtime_counts"]=counts
    models["busy"] = bool(models.get("busy", False))
    conn=_connections.get(row["id"])
    now=time.monotonic()
    models["ram_admission"]=(conn.ram_admission if conn and conn.reliability_capable
                             and now-conn.last_telemetry_at<=30 else {})
    models["memory_accounting"]=_safe_memory_accounting(models.get("memory_accounting"))
    models["failure_cooldowns"]={mid:{"remaining_seconds":round(v[0]-now,2),"code":v[3],"failures":v[1]}
                                 for mid,v in conn.model_failures.items() if v[0]>now} if conn else {}
    models["ram_cooldown_seconds"]=round(max(0.,conn.ram_cooldown_until-now),2) if conn else 0.
    concurrent=bool(conn and getattr(conn,"concurrency_capable",False))
    max_slots=min(maximum,max(1,_nonnegative_int(models.get("concurrent_max")))) if concurrent else 1
    models["concurrent_max"]=max_slots
    models["concurrent_slots"]=min(max_slots,_effective_parallel_slots(conn,time.monotonic())) if concurrent else 1
    models["concurrency_calibration"]=conn.calibration if concurrent and getattr(conn,"auto_concurrency",False) else None
    models["concurrency_state"]=("disabled" if concurrency_mode()!="auto" else
        "approved" if models["concurrent_slots"]>1 else
        "sequential" if models["concurrency_calibration"] and not models["concurrency_calibration"]["approved"] else
        "uncalibrated" if concurrent else "legacy_or_single_core")
    models["concurrent_active"]=min(max_slots,_nonnegative_int(models.get("concurrent_active"))) if concurrent else 0
    active_models=models.get("concurrent_active_models")
    models["concurrent_active_models"]=list(dict.fromkeys(
        mid for mid in active_models[:MAX_CATALOG_MODELS]
        if isinstance(mid,str) and mid in CATALOG
    ))[:max_slots] if concurrent and isinstance(active_models,list) else []
    models["concurrent_ready_models"]=sorted(conn.parallel_ready_models) if concurrent else []
    models["running_tasks"] = min(max_slots, _nonnegative_int(models.get("running_tasks")))
    models["prefetch_pending"]=min(1,_nonnegative_int(models.get("prefetch_pending")))
    models["disk_used_bytes"] = _nonnegative_int(models.get("disk_used_bytes"))
    models["disk_limit_bytes"] = _nonnegative_int(models.get("disk_limit_bytes"))
    models["host_updater"] = _safe_host_updater(models.get("host_updater"))
    models["network"] = _safe_worker_network(models.get("network"))
    return {
        "id": row["id"], "name": row["name"], "online": row["id"] in _connections,
        "update_protocol": bool(_connections.get(row["id"]) and
                                _connections[row["id"]].update_capable),
        "update_notice_revision": (
            _connections[row["id"]].last_update_notice
            if row["id"] in _connections else ""
        ),
        "update_draining": bool(conn and _worker_draining(conn)),
        "update_drain_until": _nonnegative_int(row.get("update_drain_until")),
        "allow_private": bool(row["allow_private"]), "revoked": bool(row["revoked"]),
        "hardware": hardware, "models": models, "last_seen": row["last_seen"],
    }


def _safe_runtime_sample(value: Any) -> dict[str, Any] | None:
    """Strictly allowlisted, ephemeral data from an authenticated untrusted worker."""
    if not isinstance(value, dict):
        return None
    phase = value.get("phase")
    if phase not in ("idle", "starting", "connecting", "disconnected",
                     "checking disk / downloading", "loading into RAM", "unloading",
                     "benchmarking", "command", "preparing inference", "generating"):
        return None
    model = value.get("model")
    kind = value.get("kind")
    loaded = value.get("loaded_model")
    sample = {"phase": phase,
              "loaded_model": loaded if isinstance(loaded, str) and loaded in CATALOG else None,
              "model": model if isinstance(model, str) and model in CATALOG else None,
              "kind": kind if kind in ("inference", "self-test", "install", "test", "load", "unload", "delete") else None}
    for key, limit in (("cpu", 100), ("container_cpu", 100),
                       ("generation_tps", 10**6), ("elapsed_seconds", 7 * 86400)):
        number = value.get(key)
        sample[key] = (round(float(number), 2) if type(number) in (float, int)
                       and 0 <= number <= limit and math.isfinite(number) else None)
    for key, limit in (("ram_used", 2**53), ("ram_limit", 2**53),
                       ("llama_rss", 2**53), ("decoded_tokens", 10**9)):
        number = value.get(key)
        sample[key] = number if type(number) is int and 0 <= number <= limit else None
    if phase != "generating":
        sample["generation_tps"] = sample["decoded_tokens"] = None
    return sample


@dataclass
class NodeConnection:
    ws: WebSocket
    node_id: str
    pending: dict[str, asyncio.Queue] = field(default_factory=dict)
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    catalog_capable: bool = False
    update_capable: bool = False
    prefetch_capable: bool = False
    runtime_capable: bool = False
    smart_preload_capable: bool = False
    concurrency_capable: bool = False
    auto_concurrency: bool = False
    calibration: dict | None = None
    calibration_until: float = 0.0
    worker_calibrated_models: set[str] = field(default_factory=set)
    calibration_tried: dict[tuple[str,str],float] = field(default_factory=dict)
    parallel_slots: int = 1
    parallel_ready_models: frozenset[str] = field(default_factory=frozenset)
    resident_models: frozenset[str] = field(default_factory=frozenset)
    legacy_ready_model: str | None = None
    reliability_capable: bool = False
    prepared_capable: bool = False
    ram_admission: dict = field(default_factory=dict)
    maintenance_busy: bool = False
    update_drain_until: int = 0
    model_failures: dict = field(default_factory=dict)
    ram_cooldown_until: float = 0.0
    service_history: OrderedDict = field(default_factory=OrderedDict)
    build_revision: str = ""
    last_update_notice: str = ""
    last_policy_signature: tuple | None = None
    connected_at: float = field(default_factory=time.monotonic)
    last_telemetry_at: float = field(default_factory=time.monotonic)
    runtime_sample: dict[str, Any] | None = None
    runtime_received_at: float = 0.0
    runtime_sequence: int = 0
    closed: bool = False

    async def send(self, message: dict[str, Any]) -> None:
        async with self.write_lock:
            await self.ws.send_json(message)


class ComputeInferenceError(RuntimeError):
    """A dispatch may have executed. Never automatically try another provider."""
    def __init__(self, outcome: str, reason: str, status_code: int = 502):
        self.outcome, self.reason, self.status_code = outcome, reason, status_code
        super().__init__("Compute inference " + reason.replace("_", " "))


class _PreparedRetracted(Exception):
    """Internal handoff, raised only after an explicit pending-only ACK."""
    def __init__(self, reservation):
        self.reservation=reservation


# Private internal marker, not a worker-authored wire message.
_TRANSPORT_LOST = object()


def _disconnect_pending(conn: NodeConnection) -> None:
    conn.closed = True
    for queue in list(conn.pending.values()):
        try:
            queue.put_nowait(_TRANSPORT_LOST)
        except asyncio.QueueFull:
            # Once buffered chunks are consumed, _pending_item observes closed.
            pass


async def _pending_item(conn: NodeConnection, queue: asyncio.Queue, timeout: float):
    if conn.closed and queue.empty():
        return _TRANSPORT_LOST
    # Python 3.11 wait_for can swallow external cancellation when the
    # awaited child finishes in the same event-loop turn. Keep the await
    # in the caller task and distinguish its deadline from cancellation.
    async with asyncio.timeout(timeout):
        return await queue.get()


def _forget_pending(conn: NodeConnection, request_id: str, queue: asyncio.Queue) -> None:
    conn.pending.pop(request_id, None)
    # Unblock a receiver awaiting put() if a consumer stopped mid-stream.
    while not queue.empty():
        queue.get_nowait()


async def _close_replaced_connection(old: "NodeConnection") -> None:
    """Close an obsolete WSS session without blocking the registry lock."""
    try:
        await asyncio.wait_for(old.ws.close(code=1012), timeout=3)
    except (asyncio.TimeoutError, RuntimeError, OSError, WebSocketDisconnect):
        pass  # New connection is already authoritative; stale WSS cannot route.


async def _activate_connection(conn: "NodeConnection") -> None:
    """Make a healthy reconnect authoritative without waiting for stale TCP."""
    async with _registry_lock:
        old = _connections.get(conn.node_id)
        _connections[conn.node_id] = conn
    if old and old is not conn:
        _disconnect_pending(old)
        elapsed = max(0, min(int(time.monotonic() - old.connected_at), 30 * 86400))
        gap = max(0, min(int(time.monotonic() - old.last_telemetry_at), 3600))
        _event(conn.node_id, "connection_replaced",
               detail=f"old_uptime_s={elapsed} telemetry_gap_s={gap}")
        task = asyncio.create_task(_close_replaced_connection(old))
        _retiring_connections.add(task)
        task.add_done_callback(_retiring_connections.discard)


async def _dispatch(node_id: str, message: dict[str, Any], *, timeout: float = 900.0, idle_only=False):
    # Admin install/load/test commands use the same exclusive slot. They
    # never take a prefetch lease or race an already-reserved inference.
    _,token,conn,_,_=await _reserve_pool(
        [{"node_id":node_id,"model":message.get("model")}],
        timeout=0 if idle_only else None, allow_prefetch=False)
    request_id = uuid.uuid4().hex
    queue: asyncio.Queue = asyncio.Queue(maxsize=64)
    conn.pending[request_id] = queue
    message = {**message, "id": request_id}
    terminal=False
    try:
        if conn.closed or _connections.get(node_id) is not conn:
            terminal=True
            raise RuntimeError("Worker connection changed")
        async with asyncio.timeout(15):
            await conn.send(message)
        while True:
            try:
                item = await _pending_item(conn, queue, timeout)
            except asyncio.TimeoutError as exc:
                raise RuntimeError("Worker timed out") from exc
            if item is _TRANSPORT_LOST:
                raise RuntimeError("Worker disconnected")
            if item.get("type") == "error":
                terminal=True
                raise RuntimeError(str(item.get("error", "Worker error"))[:500])
            if item.get("type") in ("result", "end"):
                terminal=True
                return item
    finally:
        _forget_pending(conn, request_id, queue)
        if not terminal and not conn.closed and _connections.get(node_id) is conn:
            # An interrupted maintenance command may still change the model.
            # Do not let the same session accept inference until it reconnects.
            _disconnect_pending(conn)
            task=asyncio.create_task(_close_replaced_connection(conn))
            _retiring_connections.add(task)
            task.add_done_callback(_retiring_connections.discard)
        _release(node_id,token)


_active_inference_attempts: set[str] = set()
_audit_write_failures = 0
_INFERENCE_TIMEOUT = 3600


def _write_inference_audit(sql: str, args: tuple, *, prune: bool = False) -> None:
    """Best-effort metadata only. Never let a failed audit write break inference."""
    global _audit_write_failures
    try:
        # Separate short timeout from the ordinary 15-second SQLite path.
        with sqlite3.connect(str(core.DB_PATH), timeout=0.1) as db:
            db.execute(sql, args)
            if prune:
                db.execute("DELETE FROM ComputeInferenceAttempts WHERE started_at < ?",
                           (time.time() - 30 * 86400,))
    except sqlite3.Error:
        _audit_write_failures += 1
        logging.getLogger(__name__).warning("Compute inference audit write failed")


_WORKER_PHASES=frozenset({"storage_ms","load_ms","prepare_ms","backend_ms"})
_PROXY_PHASES=frozenset({"global_queue_ms","accept_ms","worker_start_ms","prompt_ms","generation_ms",
                         "prompt_tokens","completion_tokens","prepared_wait_ms","relocation_count"})|_WORKER_PHASES


def _safe_phase_metrics(raw,*,worker=False):
    if not isinstance(raw,dict):
        return {}
    allowed=_WORKER_PHASES if worker else _PROXY_PHASES
    result={}
    for key in allowed:
        v=raw.get(key)
        if key.endswith("_tokens"):
            if type(v) is int and 0<=v<=10_000_000:
                result[key]=v
        elif type(v) in (int,float) and 0<=v<=86_400_000 and math.isfinite(v):
            result[key]=round(v,3)
    return result


def _backend_phases(data):
    if not isinstance(data,dict):
        return {}
    timings=data.get("timings")
    usage=data.get("usage")
    values={}
    if isinstance(timings,dict):
        values.update(prompt_ms=timings.get("prompt_ms"),generation_ms=timings.get("predicted_ms"),
                      prompt_tokens=timings.get("prompt_n"),completion_tokens=timings.get("predicted_n"))
    if isinstance(usage,dict):
        for k in ("prompt_tokens","completion_tokens"):
            if type(usage.get(k)) is int:
                values[k]=usage[k]
    return _safe_phase_metrics(values)


class _InferenceAttempt:
    def __init__(self, node_id: str, model: str, request_id: str | None, streaming: bool):
        self.id = uuid.uuid4().hex
        self.request_id = (request_id if isinstance(request_id, str)
                           and re.fullmatch(r"[0-9a-f]{32}", request_id) else self.id)
        self.node_id = node_id
        self.model = model
        self.streaming = streaming
        self.started = None
        self.first_byte_ms = None
        self.first_output_ms = None
        self.sse_buffer = b""
        self.sse_skip_line = False
        self.saw_done = False
        self.phases={}

    def begin(self):
        self.started = time.monotonic()
        _active_inference_attempts.add(self.id)
        _write_inference_audit(
            "INSERT INTO ComputeInferenceAttempts "
            "(id,request_id,node_id,model,started_at,outcome) "
            "SELECT ?,?,?,?,?, 'running' WHERE EXISTS "
            "(SELECT 1 FROM ComputeNodes WHERE id=?)",
            (self.id, self.request_id, self.node_id, self.model, time.time(), self.node_id),
            prune=True)

    def observe(self, chunk: bytes):
        if not chunk:
            return
        elapsed = (time.monotonic() - self.started) * 1000
        if self.first_byte_ms is None:
            self.first_byte_ms = elapsed
        if not self.streaming:
            return
        # Only measure the first actual output delta; role-only / usage frames
        # are not tokens. Keep at most one bounded line in transient memory.
        parts = chunk.split(b"\n")
        for index, part in enumerate(parts):
            complete = index < len(parts) - 1
            if not self.sse_skip_line:
                if len(self.sse_buffer) + len(part) > 256 * 1024:
                    self.sse_buffer = b""
                    self.sse_skip_line = True
                else:
                    self.sse_buffer += part
            if not complete:
                continue
            line = self.sse_buffer.strip()
            self.sse_buffer = b""
            if self.sse_skip_line:
                self.sse_skip_line = False
                continue
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                self.saw_done = True
                continue
            if self.first_output_ms is not None:
                continue
            try:
                event = json.loads(data)
                choices = event.get("choices", []) if isinstance(event, dict) else []
                if not isinstance(choices, list):
                    continue
                for choice in choices:
                    delta = choice.get("delta") if isinstance(choice, dict) else None
                    if not isinstance(delta, dict):
                        continue
                    if any(isinstance(delta.get(k), str) and delta[k]
                           for k in ("content", "reasoning_content", "reasoning")) or delta.get("tool_calls"):
                        self.first_output_ms = elapsed
                        break
            except (ValueError, TypeError, UnicodeError):
                pass

    def finish(self, outcome: str, reason: str):
        if self.started is None:
            return
        elapsed = (time.monotonic() - self.started) * 1000
        _active_inference_attempts.discard(self.id)
        self.sse_buffer = b""
        _write_inference_audit(
            "UPDATE ComputeInferenceAttempts SET finished_at=?,outcome=?,reason=?,"
            "first_byte_ms=?,first_output_ms=?,elapsed_ms=?,phases_json=? WHERE id=?",
            (time.time(), outcome, reason, self.first_byte_ms,
             self.first_output_ms, elapsed,json.dumps(_safe_phase_metrics(self.phases)),self.id))
        self.started = None


async def _stream(node_id: str, model: str, payload: dict[str, Any], *,
                  visibility: str = "private", attempt: _InferenceAttempt,
                  reservation: tuple, relocate=None):
    # Recheck privacy and policy immediately before dispatch, including SSE.
    current = _record(node_id)
    if not current or current["revoked"]:
        raise HTTPException(403, "Compute node has been revoked or removed")
    policy = _model_policy()
    if policy["revision"] > 1 and model not in policy["models"]:
        raise HTTPException(409, "Model disabled by current compute policy")
    if visibility == "private" and not bool(current["allow_private"]):
        raise HTTPException(403, "This compute node is not trusted for private requests")
    token,conn,prefetched,deadline = reservation
    if conn.closed or _connections.get(node_id) is not conn:
        raise ComputeQueueError("connection_changed")
    if (prefetched or attempt.phases.get("relocation_count")) and time.monotonic()>=deadline:
        raise ComputeQueueError("wait_timeout")
    request_id = attempt.id
    queue: asyncio.Queue = asyncio.Queue(maxsize=64)
    conn.pending[request_id] = queue
    terminal = False
    accepted = started = False
    queued_ack=False
    move=None
    retract_sent=False
    retract_deadline=0.
    phase_messages=0
    try:
        # From the moment send is attempted, absence of acknowledgement does
        # not prove non-execution. Do not retry on another endpoint.
        attempt.begin()
        if not conn.prefetch_capable:
            with _reservation_lock:
                lease=_lease_predictions.get(token)
                if lease is not None:
                    lease["started"]=time.monotonic()
        async with asyncio.timeout(15):
            message={"type":"run","id":request_id,"model":model,"payload":payload}
            with _reservation_lock:
                pending=_parallel_pending.get(node_id)
                if (token in _parallel_reservations.get(node_id,{})
                        or (pending is not None and pending[0]==token)):
                    message["concurrent_run"]=True
                    lease=_lease_predictions.get(token)
                    if lease is not None:
                        lease["parallel"]=True
            if prefetched:
                message["queue_wait_ms"]=max(1,int((deadline-time.monotonic())*1000))
            await conn.send(message)
        while True:
            # One attempt per logical request; no additional round trip on the
            # normal path. Do not send retract until a queued ACK was received.
            probing=(relocate is not None and prefetched and queued_ack and not started
                     and getattr(conn,"prepared_capable",False) and not retract_sent)
            if probing:
                move=relocate()
                if move is not None:
                    retract_sent=True
                    retract_deadline=min(deadline,time.monotonic()+2.)
                    async with asyncio.timeout(max(.001,retract_deadline-time.monotonic())):
                        await conn.send({"type":"retract","id":request_id})
                    probing=False
            try:
                timeout=_INFERENCE_TIMEOUT
                if conn.prefetch_capable and not accepted:
                    timeout=min(timeout,15)
                if prefetched and not started:
                    remaining=deadline-time.monotonic()
                    if remaining<=0:
                        raise asyncio.TimeoutError
                    timeout=min(timeout,remaining)
                if move is not None:
                    timeout=min(timeout,max(.001,retract_deadline-time.monotonic()))
                poll=probing and timeout>.25
                item = await _pending_item(conn, queue, .25 if poll else timeout)
            except asyncio.TimeoutError as exc:
                if move is not None:
                    raise ComputeInferenceError("uncertain","prepared_retract_timeout",504) from exc
                if probing and time.monotonic()<deadline:
                    continue
                reason="queue_start_timeout" if prefetched and not started else "timeout"
                raise ComputeInferenceError("uncertain", reason, 504) from exc
            if item is _TRANSPORT_LOST:
                raise ComputeInferenceError("uncertain", "transport_lost")
            kind=item.get("type")
            if kind=="retracted":
                if move is None or started or not retract_sent:
                    raise ComputeInferenceError("uncertain","invalid_retract_ack")
                terminal=True
                target,move=move,None
                attempt.phases["prepared_wait_ms"]=(time.monotonic()-attempt.started)*1000
                _queue_counts["prepared_retracted"]+=1
                raise _PreparedRetracted(target)
            if kind=="retract_denied":
                if not retract_sent:
                    raise ComputeInferenceError("uncertain","invalid_retract_ack")
                if move is not None:
                    _release(move[0]["node_id"],move[1])
                    move=None
                _queue_counts["prepared_retract_denied"]+=1
                continue
            if kind=="phase" and conn.reliability_capable:
                phase_messages+=1
                if phase_messages>3 or (conn.prefetch_capable and not started):
                    raise ComputeInferenceError("uncertain","invalid_phase_report")
                attempt.phases.update(_safe_phase_metrics(item.get("metrics"),worker=True))
                continue
            if kind=="accepted" and conn.prefetch_capable:
                accepted=True
                queued_ack=item.get("queued") is True
                attempt.phases["accept_ms"]=(time.monotonic()-attempt.started)*1000
                continue
            if kind=="started" and conn.prefetch_capable:
                if not accepted or started:
                    raise ComputeInferenceError("uncertain","invalid_start_ack")
                started=True
                if move is not None:
                    _release(move[0]["node_id"],move[1])
                    move=None
                attempt.phases["worker_start_ms"]=(time.monotonic()-attempt.started)*1000
                with _reservation_lock:
                    _started_reservations[token]=(conn,model)
                    lease=_lease_predictions.get(token)
                    if lease is not None:
                        lease["started"]=time.monotonic()
                    pending=_parallel_pending.get(node_id)
                    if pending is not None and pending[0]==token:
                        _parallel_pending.pop(node_id)
                        _parallel_reservations.setdefault(node_id,{})[token]=model
                continue
            if kind=="chunk":
                if conn.prefetch_capable and not started:
                    raise ComputeInferenceError("uncertain","missing_start_ack")
                try:
                    data = base64.b64decode(item["body"], validate=True)
                except (ValueError, TypeError, KeyError) as exc:
                    raise ComputeInferenceError("failed", "invalid_chunk") from exc
                if len(data) > 65536:
                    raise ComputeInferenceError("failed", "oversized_chunk")
                attempt.observe(data)
                yield data
            elif item.get("type") == "end":
                terminal = True
                if conn.prefetch_capable and not started:
                    raise ComputeInferenceError("failed","missing_start_ack")
                if item.get("status") != 200:
                    _worker_failure(conn,model,"unknown_error",time.monotonic())
                    raise ComputeInferenceError("failed", "worker_end_error")
                conn.model_failures.pop(model,None)
                return
            elif item.get("type") == "cancelled" and conn.prefetch_capable:
                terminal=True
                raise ComputeInferenceError("cancelled","worker_cancelled")
            elif item.get("type") == "error":
                terminal = True
                # Untrusted text/code cannot prove that execution never happened.
                code=item.get("code") if conn.reliability_capable else None
                if not isinstance(code,str) or code not in _WORKER_FAILURES:
                    code="unknown_error"
                _worker_failure(conn,model,code,time.monotonic())
                reason="worker_error" if code=="unknown_error" else "worker_"+code
                raise ComputeInferenceError("failed",reason,504 if code=="prefetch_expired" else 502)
    except (asyncio.CancelledError, GeneratorExit, ComputeInferenceError, _PreparedRetracted):
        raise
    except Exception as exc:
        raise ComputeInferenceError("uncertain", "dispatch_or_transport_error") from exc
    finally:
        if move is not None:
            _release(move[0]["node_id"],move[1])
        # A negotiated worker may still hold the pending request or be
        # promoting it. Never reuse its lease without a terminal acknowledgement.
        with _reservation_lock:
            _started_reservations.pop(token,None)
        try:
            if not terminal and not conn.closed and _connections.get(node_id) is conn:
                with CancelScope(shield=True):
                    try:
                        async with asyncio.timeout(2):
                            await conn.send({"type":"cancel","id":request_id})
                            if conn.prefetch_capable:
                                while True:
                                    item=await _pending_item(conn,queue,2)
                                    if item is _TRANSPORT_LOST:
                                        break
                                    if item.get("type") in ("cancelled","end","error"):
                                        terminal=True
                                        break
                    except Exception:
                        pass
        finally:
            if conn.prefetch_capable and not terminal and not conn.closed and _connections.get(node_id) is conn:
                # Also fence if cleanup itself was externally cancelled.
                _disconnect_pending(conn)
                task=asyncio.create_task(_close_replaced_connection(conn))
                _retiring_connections.add(task)
                task.add_done_callback(_retiring_connections.discard)
            _forget_pending(conn,request_id,queue)


def model_recommendations(row: dict[str, Any]) -> dict[str, Any]:
    """Conservative suitability hints, not a promise that inference will succeed."""
    try:
        hw = json.loads(row["hardware_json"])
        state = json.loads(row["models_json"])
    except (TypeError, ValueError):
        hw, state = {}, {}
    if not isinstance(hw, dict):
        hw = {}
    if not isinstance(state, dict):
        state = {}
    ram_limit = _nonnegative_int(hw.get("memory_limit_bytes"))
    ram_available = _nonnegative_int(hw.get("memory_available_bytes"))
    host_disk_free = _nonnegative_int(hw.get("disk_free_bytes"))
    disk_quota = _nonnegative_int(state.get("disk_limit_bytes"))
    installed = state.get("installed") if isinstance(state.get("installed"), list) else []
    recommendations = {}
    for mid, model in CATALOG.items():
        reserve = min(2 * 1024**3, max(512 * 1024**2, ram_limit // 8))
        headroom = max(128 * 1024**2, min(256 * 1024**2, ram_limit // 8))
        required_ram = int(model["size"] * 1.25) + reserve + headroom
        required_disk = max(int(model["size"] * 1.15), int(model["size"] + 16 * 1024**2))
        if not ram_limit or not host_disk_free or not disk_quota:
            grade, reason = "unknown", "Waiting for hardware telemetry"
        elif ram_limit < required_ram:
            grade, reason = "too_large", "Exceeds configured worker RAM limit"
        elif required_disk > disk_quota:
            grade, reason = "too_large", "Exceeds configured model storage quota"
        elif mid not in installed and host_disk_free < required_disk:
            grade, reason = "too_large", "Insufficient physical disk space"
        elif ram_available < required_ram and state.get("active") != mid:
            grade, reason = "possible", "Fits RAM limit but current model may need unloading"
        elif ram_limit < required_ram * 1.3:
            grade, reason = "possible", "Close to configured RAM limit; test before production"
        else:
            grade, reason = "recommended", "Fits conservative CPU RAM and disk estimates"
        recommendations[mid] = {
            "grade": grade, "reason": reason, "estimated_ram_bytes": required_ram,
            "estimated_download_bytes": required_disk, "installed": mid in installed,
        }
    return recommendations


def endpoints(model: str, *, inspect_only: bool = False) -> list[dict[str, Any]]:
    """Dynamic provider candidates; never infer private-data consent."""
    if not model.startswith("local/"):
        return []
    model_id = model.partition("/")[2]
    if model_id not in CATALOG:
        return []
    # Diagnostics must not initialize tables or refresh the shared catalogue.
    policy = _model_policy(initialize=False) if inspect_only else _model_policy()
    placement_auto = (_placement_mode(initialize=False) if inspect_only else _placement_mode()) == "auto"
    with _db() as db:
        rows = db.execute("SELECT * FROM ComputeNodes WHERE revoked=0 ORDER BY allow_private DESC, last_seen DESC").fetchall()
    selected = policy["models"]
    managed = policy["revision"] > 1
    result = []
    for row in rows:
        node = dict(row)
        if node["id"] not in _connections:
            continue
        try:
            models = json.loads(node["models_json"])
        except (ValueError, TypeError):
            continue
        conn=_connections.get(node["id"])
        current_ready = models.get("active") == model_id and bool(models.get("ready"))
        if conn is not None and conn.runtime_capable:
            current_ready=(time.monotonic()-conn.last_telemetry_at<=30 and
                           model_id in conn.resident_models)
        test_state = models.get("capabilities") if isinstance(models.get("capabilities"), dict) else {}
        verified = isinstance(test_state.get(model_id), dict) and test_state[model_id].get("status") == "supported"
        # Managed routing exposes *tested* models, even when another GGUF
        # currently occupies the worker's single llama.cpp runtime slot.
        if managed:
            if model_id not in selected or not verified:
                continue
            if placement_auto:
                try:
                    hardware = json.loads(node["hardware_json"])
                except (TypeError, ValueError):
                    hardware = {}
                assigned = models_for_node(selected, CATALOG, hardware, models) if isinstance(hardware, dict) else selected
                if model_id not in assigned:
                    continue
        elif not current_ready:
            continue
        public = _public_node(node)
        benchmark = public["models"].get("capabilities", {}).get(model_id, {}).get("benchmark", {})
        with _reservation_lock:
            reserved = _node_reserved(node["id"])
        result.append({
            "name": "compute-" + node["id"][:8], "api_mode": "compute_worker",
            **({"worker_name": node["name"]} if inspect_only else {}),
            "node_id": node["id"], "model": model_id,
            "allow_private": bool(node["allow_private"]),
            "model_metadata": {"context_tokens": CATALOG[model_id]["ctx"]},
            "compute_metrics": {
                "warm": current_ready,
                "busy": reserved or public["models"].get("busy", False),
                "benchmark": benchmark,
            },
        })
    return result


def automatic_endpoints(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Resolve local/auto to one model using only privacy-eligible workers.

    Select the model *after* filtering untrusted nodes. Otherwise an untrusted
    quality model can hide a smaller trusted model, causing a private request
    to fail even though it could be served safely.
    """
    visibility = payload.get("aiproxy_visibility", "private")
    if visibility not in ("private", "public"):
        raise ValueError("aiproxy_visibility must be private or public")
    policy = _model_policy()
    approved = policy["models"] if policy["revision"] > 1 else list(CATALOG)
    candidates = [candidate for mid in approved for candidate in endpoints("local/" + mid)]
    if visibility == "private":
        candidates = [candidate for candidate in candidates if candidate.get("allow_private") is True]
    return select_auto_candidates(candidates, payload, CATALOG)


def prepare_worker_thinking(payload: dict[str, Any]) -> dict[str, Any]:
    """Configure per-request thinking with a bounded reasoning token budget.

    The worker defaults to reasoning ON. llama.cpp accepts enable_thinking via
    chat_template_kwargs, and reasoning_budget_tokens at request level. The
    budget forces the thinking block to end early, reserving tokens for visible
    content instead of exhausting max_tokens entirely on reasoning.
    """
    body = dict(payload)
    body.pop("aiproxy_compute_tier", None)
    explicit_think = "think" in body
    think = body.pop("think") if explicit_think else None
    if explicit_think and type(think) is not bool:
        raise HTTPException(400, "think must be true or false")

    original_kwargs = body.get("chat_template_kwargs", {})
    if not isinstance(original_kwargs, dict):
        raise HTTPException(400, "chat_template_kwargs must be an object")
    template_think = original_kwargs.get("enable_thinking", True)
    if type(template_think) is not bool:
        raise HTTPException(400, "chat_template_kwargs.enable_thinking must be boolean")
    if explicit_think and think and body.get("reasoning_effort") == "none":
        raise HTTPException(400, "think=true conflicts with reasoning_effort=none")

    # Explicit think wins over template knobs; otherwise retain the worker's
    # default ON setting (or an explicit OpenAI reasoning_effort=none).
    if explicit_think:
        body["chat_template_kwargs"] = {**original_kwargs, "enable_thinking": think}
    else:
        think = template_think
    if body.get("reasoning_effort") == "none":
        think = False

    if not think:
        return body

    # Respect every known completion cap; do not inflate a caller's limit.
    caps = []
    for field in ("max_tokens", "max_completion_tokens", "n_predict"):
        raw = body.get(field)
        if raw is not None:
            if type(raw) is not int or raw <= 0:
                raise HTTPException(400, f"{field} must be a positive integer")
            caps.append(raw)
    completion_cap = min(caps) if caps else None

    provided = [name for name in ("reasoning_budget_tokens", "thinking_budget_tokens")
                if name in body]
    if len(provided) > 1:
        raise HTTPException(400, "Specify one reasoning budget field")
    if provided:
        value = body[provided[0]]
        if type(value) is not int or value < 0:
            raise HTTPException(400, "reasoning budget must be a nonnegative integer")
        if completion_cap is not None and value >= completion_cap:
            raise HTTPException(400, "reasoning budget must be below max_tokens")
        # Always use llama.cpp's canonical field.
        body.pop(provided[0])
        body["reasoning_budget_tokens"] = value
    else:
        # For 512 output tokens, budget 128 for thought and leave 384 for answer.
        # Without a stated cap, still avoid unbounded CPU thinking.
        body["reasoning_budget_tokens"] = (
            min(256, completion_cap // 4) if completion_cap is not None else 192
        )
    return body

class _ComputeStreamingResponse(StreamingResponse):
    """Release a reservation even if ASGI fails before starting the iterator."""
    def __init__(self, iterator, node_id: str, token: str):
        self._worker_iterator = iterator
        self._worker_node = node_id
        self._worker_token = token
        self.compute_stream_error = None
        super().__init__(iterator, media_type="text/event-stream")

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with CancelScope(shield=True):
                try:
                    # Production metering may wrap the original iterator.
                    close = getattr(self.body_iterator, "aclose", None)
                    if close is not None:
                        await close()
                finally:
                    try:
                        await self._worker_iterator.aclose()
                    finally:
                        prepared=getattr(self,"_prepared_cleanup",None)
                        if prepared is not None:
                            await prepared()
                        _release(self._worker_node, self._worker_token)


async def forward(endpoint: dict[str, Any], payload: dict[str, Any], *,
                  request_id: str | None = None, candidates=None,
                  on_selected=None, disconnected=None, queue_timeout=None,
                  allow_prefetch=True, free_pool_scope=False) -> Response:
    """Bridge inference via one compatible-pool reservation and WSS audit."""
    visibility = payload.pop("aiproxy_visibility", "private")
    if visibility not in ("private", "public"):
        raise HTTPException(400, "Invalid aiproxy_visibility")
    payload = prepare_worker_thinking(payload)
    pool=[]
    seen=set()
    denied_private=False
    for e in candidates or [endpoint]:
        node=e["node_id"]
        if e.get("model")!=endpoint["model"] or node in seen:
            continue
        seen.add(node)
        current=_record(node)
        if not current or current["revoked"]:
            continue
        if visibility=="private" and not bool(current["allow_private"]):
            denied_private=True
            continue
        if (core.provider_cooldown_remaining(e)>0
                or (free_pool_scope and core.provider_cooldown_remaining(e, scope=core.FREE_POOL_UNAVAILABLE_SCOPE)>0)
                or core.provider_preflight_skip_reason(payload,e)):
            continue
        pool.append(e)
    if not pool:
        if denied_private:
            raise HTTPException(403,"This compute node is not trusted for private requests")
        raise HTTPException(403,"No eligible compute worker (revoked, removed or unavailable)")
    if endpoint["model"] in CATALOG:
        _smart_preload_demand[endpoint["model"]] = time.monotonic()
    endpoint,token,conn,prefetched,deadline=await _reserve_pool(
        pool, timeout=queue_timeout, disconnected=disconnected, allow_prefetch=allow_prefetch, inference=True, payload=payload)
    node_id=endpoint["node_id"]
    try:
        if on_selected is not None:
            on_selected(endpoint)
        streaming = bool(payload.get("stream"))
        attempt = _InferenceAttempt(node_id, endpoint["model"], request_id, streaming)
        prediction=_lease_predictions.get(token)
        if prediction and "global_queue_ms" in prediction:
            attempt.phases["global_queue_ms"]=prediction["global_queue_ms"]
        logical_id=attempt.request_id

        async def relocated_source():
            nonlocal endpoint, node_id, token, conn, prefetched, deadline, attempt
            relocated=False
            while True:
                can_move=(not relocated and prefetched and getattr(conn,"prepared_capable",False)
                          and token not in _parallel_reservations.get(node_id,{})
                          and node_id not in _parallel_pending)
                def choose():
                    return _reserve_relocation(pool,node_id,conn,token,payload,deadline,
                                               visibility,free_pool_scope)
                stream_kwargs=dict(visibility=visibility,attempt=attempt,
                                   reservation=(token,conn,prefetched,deadline))
                if can_move:
                    stream_kwargs["relocate"]=choose
                inner=_stream(node_id,endpoint["model"],payload,**stream_kwargs)
                try:
                    async for chunk in inner:
                        yield chunk
                    return
                except _PreparedRetracted as exc:
                    # Only this explicit proof authorizes a new wire attempt.
                    # Switch ownership synchronously before any await.
                    attempt.finish("retracted","prepared_retracted")
                    _release(node_id,token)
                    endpoint,token,conn,prefetched,deadline=exc.reservation
                    node_id=endpoint["node_id"]
                    relocated=True
                    attempt=_InferenceAttempt(node_id,endpoint["model"],logical_id,streaming)
                    prediction=_lease_predictions.get(token,{})
                    attempt.phases["global_queue_ms"]=prediction.get("global_queue_ms",0.)
                    attempt.phases["relocation_count"]=1
                    _queue_counts["prepared_relocated"]+=1
                    if on_selected is not None:
                        on_selected(endpoint)
                    if time.monotonic()>=deadline:
                        raise ComputeInferenceError("failed","prepared_deadline_expired",504)
                except (ComputeQueueError,HTTPException) as exc:
                    if relocated:
                        raise ComputeInferenceError("failed","prepared_destination_unavailable",503) from exc
                    raise
                finally:
                    with CancelScope(shield=True):
                        await inner.aclose()
        source=relocated_source()
    except BaseException:
        _release(node_id,token)
        raise

    cleaned=False
    async def cleanup(outcome, reason):
        nonlocal cleaned
        if cleaned:
            return
        cleaned=True
        with CancelScope(shield=True):
            try:
                await source.aclose()
            finally:
                if outcome=="succeeded":
                    _observe_lease_completion(token,time.monotonic())
                _release(node_id, token)
                attempt.finish(outcome, reason)

    if not streaming:
        outcome, reason = "uncertain", "unexpected_error"
        watcher=None
        if disconnected is not None:
            parent=asyncio.current_task()

            async def watch_disconnect():
                while True:
                    try:
                        if await disconnected():
                            parent.cancel()
                            return
                    except Exception:
                        return
                    await asyncio.sleep(.2)

            watcher=asyncio.create_task(watch_disconnect())
        try:
            chunks: list[bytes] = []
            total = 0
            async for chunk in source:
                total += len(chunk)
                if total > 8 * 1024 * 1024:
                    raise ComputeInferenceError("failed", "response_too_large", 413)
                chunks.append(chunk)
            try:
                parsed = json.loads(b"".join(chunks))
            except (ValueError, UnicodeDecodeError) as exc:
                raise ComputeInferenceError("failed", "invalid_response") from exc
            if not isinstance(parsed, dict) or not isinstance(parsed.get("choices"), list):
                raise ComputeInferenceError("failed", "invalid_response")
            attempt.phases.update(_backend_phases(parsed))
            response = Response(content=json.dumps(parsed), media_type="application/json")
            outcome, reason = "succeeded", "completed"
            return response
        except asyncio.CancelledError:
            outcome, reason = "cancelled", "client_cancelled"
            raise
        except ComputeInferenceError as exc:
            outcome, reason = exc.outcome, exc.reason
            raise
        except HTTPException:
            # No dispatch yet (privacy, policy, offline). Safe to fall back.
            raise
        except Exception as exc:
            if attempt.started is not None:
                raise ComputeInferenceError("uncertain", "unexpected_error") from exc
            raise
        finally:
            if watcher is not None:
                watcher.cancel()
            try:
                await cleanup(outcome, reason)
            finally:
                if watcher is not None:
                    await asyncio.gather(watcher,return_exceptions=True)

    # Consume complete SSE frames, never expose a partial event or [DONE]
    # before the worker confirms its terminal state. Bound one pending frame.
    async def frames():
        buffer=bytearray()
        done=None
        async for chunk in source:
            buffer.extend(chunk)
            while True:
                boundary=re.search(br"\r?\n\r?\n",buffer)
                if boundary is None:
                    if len(buffer)>256*1024:
                        raise ComputeInferenceError("failed","oversized_sse_frame")
                    break
                if boundary.end()>256*1024:
                    raise ComputeInferenceError("failed","oversized_sse_frame")
                frame=bytes(buffer[:boundary.end()])
                del buffer[:boundary.end()]
                lines=[line[5:].lstrip() for line in frame.splitlines() if line.startswith(b"data:")]
                if not lines:
                    continue  # Ignore transport comments, not a valid response.
                data=b"\n".join(lines).strip()
                if done is not None:
                    raise ComputeInferenceError("failed","data_after_stream_done")
                if data==b"[DONE]":
                    done=frame
                    continue
                try:
                    value=json.loads(data)
                except (ValueError,TypeError) as exc:
                    raise ComputeInferenceError("failed","invalid_sse_frame") from exc
                if (not isinstance(value,dict) or value.get("error")
                        or not isinstance(value.get("choices"),list)):
                    raise ComputeInferenceError("failed","worker_stream_error")
                attempt.phases.update(_backend_phases(value))
                yield frame
        if buffer.strip() or done is None or not attempt.saw_done:
            raise ComputeInferenceError("failed","missing_stream_done")
        if attempt.first_output_ms is None:
            raise ComputeInferenceError("failed","empty_stream")
        yield done

    stream=frames()
    # Reserve/dispatch and read the first valid event before HTTP headers.
    # A queue-start failure must remain a genuine HTTP error. No replay
    # after attempted dispatch, including cancellation while waiting.
    watcher=None
    if disconnected is not None:
        parent=asyncio.current_task()
        async def watch_stream_disconnect():
            while True:
                try:
                    if await disconnected():
                        parent.cancel()
                        return
                except Exception:
                    return
                await asyncio.sleep(.2)
        watcher=asyncio.create_task(watch_stream_disconnect())
    try:
        first=await anext(stream)
    except asyncio.CancelledError:
        await cleanup("cancelled","client_cancelled")
        raise
    except ComputeInferenceError as exc:
        await cleanup(exc.outcome,exc.reason)
        raise
    except HTTPException:
        await cleanup("failed","pre_dispatch_rejected")
        raise
    except BaseException as exc:
        await cleanup("uncertain","unexpected_error")
        if isinstance(exc,Exception) and not isinstance(exc,ComputeInferenceError):
            raise ComputeInferenceError("uncertain","unexpected_error") from exc
        raise
    finally:
        if watcher is not None:
            watcher.cancel()
            await asyncio.gather(watcher,return_exceptions=True)

    async def reserved_stream():
        outcome, reason = "cancelled", "client_cancelled"
        try:
            yield first
            async for frame in stream:
                yield frame
            outcome, reason = "succeeded", "completed"
        except (asyncio.CancelledError, GeneratorExit):
            raise
        except Exception as exc:
            outcome,reason=(exc.outcome,exc.reason) if isinstance(exc,ComputeInferenceError) else ("uncertain","unexpected_error")
            response.compute_stream_error=reason
            # Headers are already committed. Emit a bounded sanitized OpenAI
            # error event instead of an empty successful EOF or fake [DONE].
            payload={"error":{"message":"Compute inference "+reason.replace("_"," "),
                              "type":"compute_error","code":reason}}
            yield b"data: "+json.dumps(payload,separators=(",",":")).encode()+b"\n\n"
        finally:
            with CancelScope(shield=True):
                try:
                    await stream.aclose()
                finally:
                    await cleanup(outcome,reason)

    response=_ComputeStreamingResponse(reserved_stream(),node_id,token)
    # ASGI can fail before the prepared iterator is started. In that case
    # closing an unstarted generator does not execute its finally block.
    async def close_prepared():
        try:
            await stream.aclose()
        finally:
            await cleanup("cancelled","client_cancelled")
    response._prepared_cleanup=close_prepared
    return response


_HEARTBEAT_SECONDS=15.0
_HEARTBEAT=b": compute waiting\n\n"


def sse_has_output(frame):
    """Actual output rather than heartbeat, role-only or usage frames."""
    if not isinstance(frame,bytes):
        return False
    for line in frame.splitlines():
        if not line.startswith(b"data:"):
            continue
        try:
            event=json.loads(line[5:].strip())
            choices=event.get("choices",[]) if isinstance(event,dict) else []
            for choice in choices:
                delta=choice.get("delta",{}) if isinstance(choice,dict) else {}
                if isinstance(delta,dict) and (delta.get("content") or delta.get("reasoning_content")
                                               or delta.get("reasoning") or delta.get("tool_calls")):
                    return True
        except (ValueError,TypeError):
            pass
    return False


class _HeartbeatComputeResponse(StreamingResponse):
    """Bounded single-reader bridge. After committing headers, errors are SSE.

    The pending preparation/next-frame task is owned by this response. Never
    cancel a read merely to send a heartbeat; only disconnect/close cancels it.
    """
    def __init__(self, preparation):
        self.preparation=preparation
        self.inner=None
        self.read_task=None
        self.compute_stream_error=None
        self._closed=False
        self.iterator=self._iterate()
        super().__init__(self.iterator,media_type="text/event-stream",
                         headers={"Cache-Control":"no-cache, no-transform","X-Accel-Buffering":"no"})

    async def _iterate(self):
        try:
            if not self.preparation.done():
                yield _HEARTBEAT
            while not self.preparation.done():
                done,_=await asyncio.wait({self.preparation},timeout=_HEARTBEAT_SECONDS)
                if not done:
                    yield _HEARTBEAT
            self.inner=self.preparation.result()
            iterator=self.inner.body_iterator
            while True:
                self.read_task=asyncio.ensure_future(anext(iterator))
                while not self.read_task.done():
                    done,_=await asyncio.wait({self.read_task},timeout=_HEARTBEAT_SECONDS)
                    if not done:
                        yield _HEARTBEAT
                try:
                    part=self.read_task.result()
                except StopAsyncIteration:
                    break
                self.read_task=None
                yield part
            self.compute_stream_error=getattr(self.inner,"compute_stream_error",None)
        except (asyncio.CancelledError,GeneratorExit):
            raise
        except Exception as exc:
            reason=(exc.reason if isinstance(exc,(ComputeQueueError,ComputeInferenceError))
                    else "pre_dispatch_rejected" if isinstance(exc,HTTPException) else "unexpected_error")
            self.compute_stream_error=reason
            status=getattr(exc,"status_code",502)
            error={"error":{"message":"Compute request "+reason.replace("_"," "),
                            "type":"compute_error","code":reason,"status":status}}
            yield b"data: "+json.dumps(error,separators=(",",":")).encode()+b"\n\n"
        finally:
            await self.close_owned()

    async def close_owned(self):
        if self._closed:
            return
        self._closed=True
        with CancelScope(shield=True):
            for task in (self.read_task,self.preparation):
                if task is not None and not task.done():
                    task.cancel()
                if task is not None:
                    await asyncio.gather(task,return_exceptions=True)
            if self.inner is None and not self.preparation.cancelled():
                try:
                    self.inner=self.preparation.result()
                except Exception:
                    pass
            if self.inner is not None:
                try:
                    close=getattr(getattr(self.inner,"body_iterator",None),"aclose",None)
                    if close is not None:
                        await close()
                finally:
                    cleanup=getattr(self.inner,"_prepared_cleanup",None)
                    if cleanup is not None:
                        await cleanup()

    async def __call__(self,scope,receive,send):
        try:
            await super().__call__(scope,receive,send)
        finally:
            with CancelScope(shield=True):
                try:
                    close=getattr(self.body_iterator,"aclose",None)
                    if close is not None:
                        await close()
                finally:
                    await self.close_owned()


async def forward_http(endpoint,payload,**kwargs):
    """Keep normal HTTP status for immediate failures; keep slow SSE alive.

    The direct forward() API retains its prepared-response contract. ASGI owns
    disconnect monitoring after the header boundary, not the queue watcher.
    No extra inference, queue or retry is introduced.
    """
    request_id=kwargs.get("request_id")
    valid_id=isinstance(request_id,str) and re.fullmatch(r"[a-f0-9]{32}",request_id)
    if not payload.get("stream"):
        output=await forward(endpoint,payload,**kwargs)
        if valid_id:
            output.headers["X-Request-ID"]=request_id
        return output
    original_disconnect=kwargs.get("disconnected")
    committed=False
    async def disconnected():
        return bool(not committed and original_disconnect is not None and await original_disconnect())
    kwargs["disconnected"]=disconnected
    task=asyncio.create_task(forward(endpoint,payload,**kwargs))
    response=_HeartbeatComputeResponse(task)
    if valid_id:
        response.headers["X-Request-ID"]=request_id
    try:
        done,_=await asyncio.wait({task},timeout=_HEARTBEAT_SECONDS)
        if done:
            prepared=task.result()  # Immediate failure retains HTTP status.
            if not isinstance(prepared,StreamingResponse):
                if valid_id:
                    prepared.headers["X-Request-ID"]=request_id
                return prepared
        committed=True
        return response
    except BaseException:
        await response.close_owned()
        raise


@router.get("/admin/compute-setup", response_class=HTMLResponse, dependencies=[Depends(core.verify_admin)])
async def setup_page(request: Request):
    staging = os.environ.get("AIPROXY_COMPUTE_HOME_TEST") == "1"
    default_url = (
        "https://home-compute.internal:8443" if staging else
        os.environ.get("AIPROXY_PUBLIC_BASE_URL", "").strip().rstrip("/")
    )
    return core.templates.TemplateResponse(
        request=request, name="compute_setup.html",
        context={"default_worker_url": default_url,
                 "local_test_mode": staging},
    )


@router.get("/compute/install.sh", response_class=PlainTextResponse)
async def linux_install_script():
    # Public static script has no credentials, filesystem lookup is fixed.
    data = (Path(__file__).parent / "worker" / "install.sh").read_text()
    return PlainTextResponse(data, headers={
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
    })


@router.get("/compute/auto-update.sh", response_class=PlainTextResponse)
async def linux_auto_update_script():
    # Public host-only helper; no secrets or Docker access in the proxy.
    # Installs a per-user systemd timer; the worker container itself remains
    # unprivileged and is never given /var/run/docker.sock.
    data = (Path(__file__).parent / "worker" / "auto-update.sh").read_text()
    return PlainTextResponse(data, headers={
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
    })


@router.get("/compute/updater-bootstrap.sh", response_class=PlainTextResponse)
async def compute_updater_bootstrap():
    data = (Path(__file__).parent / "worker" / "updater-bootstrap.sh").read_text()
    return PlainTextResponse(data, headers={
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
    })


@router.get("/compute/updater-launcher.sh", response_class=PlainTextResponse)
async def linux_updater_launcher_script():
    data = (Path(__file__).parent / "worker" / "updater-launcher.sh").read_text()
    return PlainTextResponse(data, headers={
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
    })


@router.get("/compute/uninstall.sh", response_class=PlainTextResponse)
async def linux_uninstall_script():
    """Local operator-only uninstall helper; never executes on the proxy."""
    data = (Path(__file__).parent / "worker" / "uninstall.sh").read_text()
    return PlainTextResponse(data, headers={
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
    })


@router.get("/compute/enable-auto-updates.sh", response_class=PlainTextResponse)
async def legacy_worker_auto_update_setup_script():
    """Public, token-free helper for adopting existing production workers."""
    data = (Path(__file__).parent / "worker" / "enable-auto-updates.sh").read_text()
    return PlainTextResponse(data, headers={
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
    })


@router.post("/compute/bootstrap")
async def claim_install_plan(request: Request):
    # The short-lived random token authorizes access to pre-approved setup,
    # not an API key or the host's Docker daemon.
    if len(await request.body()) > 2048:
        raise HTTPException(413, "Bootstrap request too large")
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "Invalid request")
    token = body.get("token") if isinstance(body, dict) else None
    if not isinstance(token, str) or len(token) > 256 or len(token) < 32:
        raise HTTPException(401, "Invalid or expired setup code")
    _setup()
    with _db() as db:
        row = db.execute(
            "SELECT p.settings_json FROM ComputeInstallPlans p "
            "JOIN ComputeEnrollments e ON p.token_hash=e.token_hash "
            "WHERE p.token_hash=? AND p.expires>=? AND e.expires>=? "
            "AND e.used=0",
            (_hash(token), int(time.time()), int(time.time())),
        ).fetchone()
    if not row:
        raise HTTPException(401, "Invalid or expired setup code")
    settings = json.loads(row["settings_json"])
    # Regenerate canonical Compose from validated server-side settings, never
    # execute or forward a script supplied by the connecting machine.
    return JSONResponse({
        "compose": compose_text(settings),
        "env": env_text(settings, token),
        "name": settings["name"],
        "profile": settings["profile"],
        "local_test": settings.get("local_test", False),
    }, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


@router.post("/admin/api/compute/setup", dependencies=[Depends(require_admin_write)])
async def generate_worker_setup(request: Request) -> JSONResponse:
    """Issue short-lived credentials only on explicit admin action."""
    try:
        data = await request.json()
        settings = validate_setup(data)
        method = data.get("installation", "linux")
        if method not in ("linux", "compose"):
            raise ValueError("Invalid installation method")
        if method == "compose" and settings["profile"] != "manual":
            raise ValueError("Docker Compose requires manual resource limits")
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, str(exc)) from exc
    # This development-only switch is set exclusively by the isolated
    # localhost home-test Compose stack; never supplied by the browser.
    settings["installation"] = method
    settings["local_test"] = os.environ.get("AIPROXY_COMPUTE_HOME_TEST") == "1"
    enrollment = await create_enrollment()
    with _db() as db:
        db.execute("DELETE FROM ComputeInstallPlans WHERE expires < ?", (int(time.time()),))
        db.execute(
            "INSERT INTO ComputeInstallPlans(token_hash,settings_json,expires) "
            "VALUES(?,?,?)",
            (_hash(enrollment["token"]), json.dumps(settings), enrollment["expires_at"]),
        )
    return JSONResponse({
        "compose": compose_text(settings),
        "env": env_text(settings, enrollment["token"]),
        "install_code": enrollment["token"],
        "expires_at": enrollment["expires_at"],
        **({"standalone_compose": compose_text(settings, enrollment_token=enrollment["token"])}
           if method == "compose" else {}),
        "instructions": [
            "Save docker-compose.yml and .env in the same empty folder.",
            "Protect .env with chmod 600 .env and do not commit or share it.",
            "Run: docker compose config --quiet && docker compose pull && docker compose up -d",
            "Confirm the node is Online in SimpleAI Proxy.",
            "After enrollment succeeds, remove the one-time token from .env.",
        ],
    }, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


@router.post("/admin/api/compute/enrollments", dependencies=[Depends(require_admin_write)])
async def create_enrollment() -> dict[str, Any]:
    _setup()
    token = secrets.token_urlsafe(32)
    expiry = int(time.time()) + 900
    with _db() as db:
        db.execute("INSERT INTO ComputeEnrollments(token_hash, expires) VALUES (?, ?)", (_hash(token), expiry))
    return {"token": token, "expires_at": expiry}


@router.post("/compute/enroll")
async def enroll(request: Request) -> dict[str, str]:
    _setup()
    data = await request.json()
    token = str(data.get("token") or "")
    name = str(data.get("name") or "Compute Worker")[:80].strip() or "Compute Worker"
    if len(token) > 256 or not token:
        raise HTTPException(401, "Invalid enrollment token")
    node_id, secret = uuid.uuid4().hex, secrets.token_urlsafe(48)
    with _db() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT expires, used FROM ComputeEnrollments WHERE token_hash=?", (_hash(token),)).fetchone()
        if not row or row["used"] or row["expires"] < int(time.time()):
            raise HTTPException(401, "Invalid or expired enrollment token")
        db.execute("UPDATE ComputeEnrollments SET used=1 WHERE token_hash=?", (_hash(token),))
        db.execute("DELETE FROM ComputeInstallPlans WHERE token_hash=?", (_hash(token),))
        db.execute("INSERT INTO ComputeNodes(id,name,secret_hash,created_at) VALUES (?,?,?,?)",
                   (node_id, name, _hash(secret), int(time.time())))
    _event(node_id, "enrolled")
    return {"node_id": node_id, "node_secret": secret}


@router.post("/compute/update-drain")
async def update_drain(request: Request) -> dict[str, Any]:
    """Authenticated worker may temporarily decline new leases for itself.

    This is not a host-command channel. Persist the bounded lease across
    proxy/worker reconnects, and never cancel a reserved inference.
    """
    if len(await request.body()) > 2048:
        raise HTTPException(413, "Drain request too large")
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "Invalid request")
    if not isinstance(body, dict):
        raise HTTPException(400, "Invalid request")
    node_id, secret = body.get("node_id"), body.get("node_secret")
    lease, action = body.get("lease"), body.get("action")
    if (not isinstance(node_id, str) or not re.fullmatch(r"[0-9a-f]{32}", node_id)
            or not isinstance(secret, str) or not 1 <= len(secret) <= 256):
        raise HTTPException(401, "Invalid worker credentials")
    if (not isinstance(lease, str) or not re.fullmatch(r"[0-9a-f]{32}", lease)
            or action not in ("acquire", "release")):
        raise HTTPException(400, "Invalid drain lease")
    _setup()
    now = int(time.time())
    with _db() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT secret_hash,revoked,update_drain_until,update_drain_lease "
                         "FROM ComputeNodes WHERE id=?", (node_id,)).fetchone()
        if not row or row["revoked"] or not secrets.compare_digest(row["secret_hash"], _hash(secret)):
            raise HTTPException(401, "Invalid worker credentials")
        if row["update_drain_until"] > now and row["update_drain_lease"] != lease:
            raise HTTPException(409, "Another update drain lease is active")
        until = now + UPDATE_DRAIN_SECONDS if action == "acquire" else 0
        db.execute("UPDATE ComputeNodes SET update_drain_until=?,update_drain_lease=? WHERE id=?",
                   (until, lease if until else "", node_id))
    # No await between the durable write and fencing new reservations.
    # The supported proxy has one coordinator event loop.
    with _reservation_lock:
        conn = _connections.get(node_id)
        if conn:
            conn.update_drain_until = until
        drained = not _node_reserved(node_id)
    return {"draining": bool(until), "drained": drained, "expires_at": until}


@router.websocket("/compute/ws")
async def compute_ws(ws: WebSocket):
    await ws.accept()
    conn = None
    disconnect_reason = "unknown"
    disconnect_code = 0
    try:
        data = await asyncio.wait_for(ws.receive_json(), timeout=15)
        if not isinstance(data, dict) or data.get("type") != "auth" or data.get("protocol") != 1:
            await ws.close(code=1008)
            return
        node_id = str(data.get("node_id", ""))
        secret = str(data.get("node_secret", ""))
        if len(node_id) != 32 or len(secret) > 256:
            await ws.close(code=1008)
            return
        row = _record(node_id)
        if not row or row["revoked"] or not secrets.compare_digest(row["secret_hash"], _hash(secret)):
            await ws.close(code=1008)
            return
        conn = NodeConnection(ws=ws, node_id=node_id,
                              update_drain_until=int(row.get("update_drain_until", 0)),
                              catalog_capable=(type(data.get("catalog_protocol")) is int
                                               and data["catalog_protocol"] == 1),
                              update_capable=(type(data.get("update_protocol")) is int
                                              and data["update_protocol"] == 1),
                              prefetch_capable=(os.getenv("AIPROXY_COMPUTE_PREFETCH_ENABLED","1")=="1"
                                                and type(data.get("prefetch_protocol")) is int
                                                and data["prefetch_protocol"]==1),
                              runtime_capable=(os.getenv("AIPROXY_COMPUTE_MULTI_RUNTIME_ENABLED","1")=="1"
                                                and type(data.get("runtime_protocol")) is int
                                                and data["runtime_protocol"]==1),
                              build_revision=(data["build_revision"]
                                              if isinstance(data.get("build_revision"), str)
                                              and re.fullmatch(r"[0-9a-f]{40}",
                                                               data["build_revision"])
                                              else ""))
        conn.runtime_capable=conn.runtime_capable and conn.prefetch_capable
        conn.reliability_capable=type(data.get("reliability_protocol")) is int and data["reliability_protocol"]==1
        conn.prepared_capable=(conn.prefetch_capable and conn.reliability_capable and
            type(data.get("prepared_protocol")) is int and data["prepared_protocol"]==1)
        conn.smart_preload_capable=(conn.runtime_capable and
            type(data.get("smart_preload_protocol")) is int and data["smart_preload_protocol"] == 1)
        protocol=data.get("concurrency_protocol")
        conn.auto_concurrency=conn.runtime_capable and type(protocol) is int and protocol==2
        # Compatibility for old explicitly opted-in v1 workers only. V2 needs
        # no environment settings and starts uncalibrated (one active slot).
        conn.concurrency_capable=conn.auto_concurrency or (conn.runtime_capable
            and os.getenv("AIPROXY_COMPUTE_CONCURRENT_ENABLED","0")=="1"
            and type(protocol) is int and protocol==1)
        await _activate_connection(conn)
        await conn.send({"type":"auth_ok","protocol":1,
                         **({"prefetch_protocol":1} if conn.prefetch_capable else {}),
                         **({"runtime_protocol":1} if conn.runtime_capable else {}),
                         **({"reliability_protocol":1} if conn.reliability_capable else {}),
                         **({"prepared_protocol":1} if conn.prepared_capable else {}),
                         **({"concurrency_protocol":2 if conn.auto_concurrency else 1} if conn.concurrency_capable else {})})
        # A node's policy may differ from the globally approved model list.
        await _send_node_policy(conn)
        await _send_release_notice(conn)
        with _db() as db:
            db.execute("UPDATE ComputeNodes SET last_seen=? WHERE id=?", (int(time.time()), node_id))
        _event(node_id, "connected")
        while True:
            message = await ws.receive_json()
            if _connections.get(node_id) is not conn:
                # An obsolete connection must not overwrite fresh telemetry,
                # dispatch completions or current policy after a reconnect.
                disconnect_reason = "server_restart"
                break
            if not isinstance(message, dict):
                await ws.close(code=1008)
                break
            if len(json.dumps(message)) > 256 * 1024:
                await ws.close(code=1009)
                break
            kind = message.get("type")
            if kind == "telemetry":
                hardware = message.get("hardware", {})
                models = message.get("models", {})
                if not isinstance(hardware, dict) or not isinstance(models, dict):
                    continue
                with _db() as db:
                    old = db.execute("SELECT models_json FROM ComputeNodes WHERE id=?", (node_id,)).fetchone()
                    if old is None:
                        # The registration was permanently removed while a
                        # final heartbeat was in flight. Close without events.
                        await ws.close(code=1008)
                        break
                    db.execute("UPDATE ComputeNodes SET last_seen=?,hardware_json=?,models_json=? WHERE id=?",
                               (int(time.time()), json.dumps(hardware), json.dumps(models), node_id))
                conn.last_telemetry_at = time.monotonic()
                active_model=models.get("active")
                conn.legacy_ready_model=(active_model if isinstance(active_model,str) and active_model in CATALOG
                                         and models.get("ready") is True else None)
                if conn.reliability_capable:
                    conn.ram_admission=_safe_ram_admission(models.get("ram_admission"))
                    conn.maintenance_busy=models.get("maintenance_busy") is True
                if conn.runtime_capable:
                    maximum,residents,_=_safe_residency(models)
                    conn.resident_models=frozenset(r["model"] for r in residents)
                if conn.concurrency_capable:
                    slots=models.get("concurrent_slots")
                    conn.parallel_slots=min(slots,maximum) if type(slots) is int and 1<=slots<=4 else 1
                    eligible=models.get("concurrent_ready_models")
                    conn.parallel_ready_models=frozenset(
                        mid for mid in eligible[:MAX_CATALOG_MODELS]
                        if isinstance(mid,str) and mid in conn.resident_models
                        and mid in CATALOG and CATALOG[mid]["ctx"]<=4096
                    ) if isinstance(eligible,list) else frozenset()
                    if conn.auto_concurrency:
                        calibrated=models.get("calibrated_models")
                        conn.worker_calibrated_models={m for m in calibrated[:2]
                            if isinstance(m,str) and m in conn.parallel_ready_models} if isinstance(calibrated,list) else set()
                try:
                    previous = json.loads(old["models_json"]) if old else {}
                except (TypeError, ValueError):
                    previous = {}
                _telemetry_events(node_id, previous if isinstance(previous, dict) else {}, models)
                await _send_node_policy(conn)
            elif kind == "runtime":
                # Lightweight sampling path: never update scheduler state, policy,
                # last_seen or SQLite at this frequency. Old workers need no changes.
                now = time.monotonic()
                if now - conn.runtime_received_at >= 0.4:
                    sample = _safe_runtime_sample(message.get("sample"))
                    if sample is not None:
                        conn.runtime_sample = sample
                        conn.runtime_received_at = now
                        conn.runtime_sequence += 1
            elif kind == "diagnostic":
                # A connected node can only submit allowlisted diagnostic codes,
                # a known model ID and bounded resource numbers. Never store
                # raw subprocess stderr, prompts, responses, keys or URLs.
                try:
                    safe = validate_worker_diagnostic(message)
                except (ValueError, TypeError):
                    continue
                _event(node_id, "worker_diagnostic", model=safe["model"],
                       status=safe["level"], occurred_at=safe["occurred_at"],
                       detail=describe_worker_diagnostic(safe),
                       diagnostic_seq=safe["seq"])
                # ACK only after committing to SQLite; the worker can replay
                # pending events after an interrupted WSS connection.
                await conn.send({"type": "diagnostic_ack", "seq": safe["seq"]})
            elif kind in ("chunk","result","end","error","accepted","started","cancelled","phase","retracted","retract_denied"):
                if kind in ("retracted","retract_denied") and not conn.prepared_capable:
                    continue
                if kind=="phase" and not conn.reliability_capable:
                    continue
                if kind in ("accepted","started","cancelled") and not conn.prefetch_capable:
                    continue
                pending = conn.pending.get(str(message.get("id") or ""))
                if pending:
                    try:
                        async with asyncio.timeout(30):
                            await pending.put(message)
                    except asyncio.TimeoutError:
                        if conn.pending.get(str(message.get("id") or "")) is pending:
                            disconnect_reason = "backpressure_timeout"
                            disconnect_code = 1013
                            await ws.close(code=1013)
                            break
    except WebSocketDisconnect as exc:
        disconnect_code = exc.code if type(exc.code) is int and 1000 <= exc.code <= 4999 else 0
        disconnect_reason = (
            "clean_close" if exc.code in (1000, 1001) else
            "server_restart" if exc.code == 1012 else "transport_error"
        )
    except asyncio.TimeoutError:
        disconnect_reason = "timeout"
    except Exception:
        disconnect_reason = "proxy_error"
        disconnect_code = 1011
        try:
            await ws.close(code=1011)
        except Exception:
            pass
    finally:
        if conn:
            _disconnect_pending(conn)
            if _connections.get(conn.node_id) is conn:
                _connections.pop(conn.node_id, None)
                duration = max(0, min(int(time.monotonic() - conn.connected_at),
                                      30 * 86400))
                telemetry_gap = max(0, min(
                    int(time.monotonic() - conn.last_telemetry_at), 3600))
                _event(conn.node_id, "disconnected",
                       detail=(f"reason={disconnect_reason} code={disconnect_code} "
                               f"uptime_s={duration} telemetry_gap_s={telemetry_gap}"))


@router.get("/admin/api/compute/update-release", dependencies=[Depends(core.verify_admin)])
async def worker_release_status() -> dict[str, Any]:
    """Published-release metadata only; no worker secrets or raw payloads."""
    return {"revision": _latest_worker_release or None,
            "last_checked_at": _release_last_checked,
            "last_success_at": _release_last_success,
            "source": _release_source,
            "error": _release_last_error or None,
            "poll_seconds": 120 if _release_last_error else 300,
            "mechanism": "WSS notice + host listener; systemd timer fallback"}


@router.get("/admin/api/compute/nodes", dependencies=[Depends(core.verify_admin)])
async def list_nodes() -> dict[str, Any]:
    _setup()
    with _db() as db:
        rows = db.execute("SELECT * FROM ComputeNodes ORDER BY created_at DESC").fetchall()
    return {"nodes": [_public_node(dict(row)) for row in rows]}


@router.get("/admin/api/compute/queue", dependencies=[Depends(core.verify_admin)])
async def compute_queue_status():
    return JSONResponse(queue_status(),headers={"Cache-Control":"no-store"})


@router.get("/admin/api/compute/live", dependencies=[Depends(core.verify_admin)])
async def live_nodes():
    """Current connection-local samples; no database I/O and no historical replay."""
    now = time.monotonic()
    samples = {}
    for node_id, conn in list(_connections.items()):
        age = now - conn.runtime_received_at
        samples[node_id] = ({"sample": conn.runtime_sample, "age_seconds": round(age, 2),
                             "sequence": conn.runtime_sequence,
                             "session": conn.connected_at}
                            if conn.runtime_sample is not None and age <= 4 else None)
    return JSONResponse({"nodes": samples}, headers={"Cache-Control": "no-store"})


@router.get("/admin/api/compute/events", dependencies=[Depends(core.verify_admin)])
async def list_events(node_id: str = "", limit: int = Query(100, ge=1, le=200)):
    """Worker lifecycle and administration metadata; no prompts or credentials."""
    _setup()
    cutoff = int(time.time()) - 30 * 86400
    with _db() as db:
        if node_id:
            rows = db.execute(
                "SELECT id,node_id,event,model,status,detail,created_at,occurred_at "
                "FROM ComputeEvents WHERE node_id=? AND created_at>=? "
                "ORDER BY id DESC LIMIT ?",
                (node_id, cutoff, limit),
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT id,node_id,event,model,status,detail,created_at,occurred_at "
                "FROM ComputeEvents WHERE created_at>=? ORDER BY id DESC LIMIT ?",
                (cutoff, limit),
            ).fetchall()
    return {"events": [dict(row) | {
        "delivery_delay_seconds": (
            max(0, row["created_at"] - row["occurred_at"])
            if row["occurred_at"] is not None else None
        )} for row in rows]}


@router.get("/admin/api/compute/inference-stats", dependencies=[Depends(core.verify_admin)])
async def inference_stats(node_id: str = "", hours: int = Query(24, ge=1, le=168)):
    """Attempt cohort by start time, separate from HTTP delivery receipts."""
    _setup()
    cutoff = time.time() - hours * 3600
    with _db() as db:
        rows = db.execute(
            "SELECT outcome,COUNT(*) AS n,AVG(first_byte_ms) AS first_byte,"
            "AVG(first_output_ms) AS first_output,AVG(elapsed_ms) AS elapsed,"
            "COUNT(first_output_ms) AS output_samples "
            "FROM ComputeInferenceAttempts WHERE started_at>=? "
            "AND (?='' OR node_id=?) AND outcome!='running' GROUP BY outcome",
            (cutoff, node_id, node_id)).fetchall()
        running = db.execute(
            "SELECT id FROM ComputeInferenceAttempts WHERE started_at>=? "
            "AND (?='' OR node_id=?) AND outcome='running'",
            (cutoff, node_id, node_id)).fetchall()
        earliest = db.execute("SELECT MIN(started_at) FROM ComputeInferenceAttempts WHERE (?='' OR node_id=?)", (node_id, node_id)).fetchone()[0]
        last_success = db.execute(
            "SELECT MAX(finished_at) FROM ComputeInferenceAttempts WHERE outcome='succeeded' AND (?='' OR node_id=?)",
            (node_id, node_id)).fetchone()[0]
        tokens = db.execute(
            "SELECT SUM(tokens),COUNT(tokens) FROM ("
            "SELECT CASE WHEN json_valid(phases_json) THEN json_extract(phases_json, '$.completion_tokens') END AS tokens "
            "FROM ComputeInferenceAttempts WHERE outcome='succeeded' AND started_at>=? AND (?='' OR node_id=?)) "
            "WHERE typeof(tokens)='integer' AND tokens BETWEEN 0 AND 10000000",
            (cutoff, node_id, node_id)).fetchone()
    counts = {key: 0 for key in ("succeeded", "failed", "cancelled", "uncertain", "running")}
    metrics = {}
    for row in rows:
        if row["outcome"] in counts:
            counts[row["outcome"]] = row["n"]
            if row["outcome"] == "succeeded":
                metrics = {"avg_first_byte_ms": row["first_byte"],
                           "avg_first_output_ms": row["first_output"],
                           "avg_elapsed_ms": row["elapsed"],
                           "first_output_samples": row["output_samples"]}
    for row in running:
        counts["running" if row["id"] in _active_inference_attempts else "uncertain"] += 1
    finished = sum(counts[k] for k in ("succeeded", "failed", "cancelled", "uncertain"))
    return {"counts": counts, "window_hours": hours, "total": finished + counts["running"],
            "success_rate": counts["succeeded"] / finished if finished else None,
            "metrics": metrics, "collection_start": earliest, "last_success_at": last_success,
            "completion_tokens": tokens[0], "completion_token_samples": tokens[1],
            "audit_write_failures_since_start": _audit_write_failures,
            "scope": "compute_attempts_started_in_window",
            "note": "Orphaned attempts are uncertain. First output is measured at proxy, not an exact token clock or client delivery receipt."}


def recent_inference_attempts(request_id="",limit=100):
    _setup()
    with _db() as db:
        rows=db.execute("SELECT id,request_id,node_id,model,started_at,finished_at,outcome,reason,"
                        "first_byte_ms,first_output_ms,elapsed_ms,phases_json FROM ComputeInferenceAttempts "
                        "WHERE (?='' OR request_id=?) ORDER BY started_at DESC LIMIT ?",
                        (request_id,request_id,limit)).fetchall()
    result=[]
    for row in rows:
        item=dict(row)
        try:
            item["phases"]=_safe_phase_metrics(json.loads(item.pop("phases_json")))
        except (ValueError,TypeError):
            item["phases"]={}
        result.append(item)
    return result


@router.get("/admin/api/compute/inference-attempts",dependencies=[Depends(core.verify_admin)])
async def inference_attempt_details(request_id: str="",limit: int=Query(100,ge=1,le=200)):
    if request_id and not re.fullmatch(r"[a-f0-9]{32}",request_id):
        raise HTTPException(400,"Invalid request ID")
    return {"attempts":recent_inference_attempts(request_id,limit)}


@router.get("/admin/api/compute/nodes/{node_id}/recommendations", dependencies=[Depends(core.verify_admin)])
async def node_recommendations(node_id: str):
    node = _record(node_id)
    if not node:
        raise HTTPException(404, "Node not found")
    return {"node_id": node_id, "models": model_recommendations(node)}


@router.post("/admin/api/compute/nodes/{node_id}/rename", dependencies=[Depends(require_admin_write)])
async def rename_node(node_id: str, request: Request):
    """Update the display label, never enrollment identity or provider ID."""
    data=await request.json()
    name=data.get("name") if isinstance(data,dict) else None
    if not isinstance(name,str):
        raise HTTPException(400,"Expected a worker name")
    name=name.strip()
    if not 1<=len(name)<=80 or any(not c.isprintable() for c in name):
        raise HTTPException(400,"Worker name must contain 1–80 printable characters")
    with _db() as db:
        result=db.execute("UPDATE ComputeNodes SET name=? WHERE id=? AND revoked=0",
                          (name,node_id))
        if not result.rowcount:
            raise HTTPException(404,"Worker not found")
    _event(node_id,"renamed")
    return {"node_id":node_id,"name":name}


@router.post("/admin/api/compute/nodes/{node_id}/trust", dependencies=[Depends(require_admin_write)])
async def set_trust(node_id: str, request: Request):
    data = await request.json()
    if type(data.get("allow_private")) is not bool:
        raise HTTPException(400, "allow_private must be a boolean")
    with _db() as db:
        result = db.execute("UPDATE ComputeNodes SET allow_private=? WHERE id=? AND revoked=0",
                            (int(data["allow_private"]), node_id))
        if not result.rowcount:
            raise HTTPException(404, "Node not found")
    _event(node_id, "private_access_enabled" if data["allow_private"]
           else "private_access_disabled")
    return {"node_id": node_id, "allow_private": data["allow_private"]}


@router.post("/admin/api/compute/nodes/{node_id}/revoke", dependencies=[Depends(require_admin_write)])
async def revoke_node(node_id: str):
    with _db() as db:
        result = db.execute("UPDATE ComputeNodes SET revoked=1,allow_private=0 WHERE id=?", (node_id,))
        if not result.rowcount:
            raise HTTPException(404, "Node not found")
    conn = _connections.get(node_id)
    if conn:
        await conn.ws.close(code=1008)
    _event(node_id, "revoked")
    return {"revoked": True}


@router.delete("/admin/api/compute/nodes/{node_id}", dependencies=[Depends(require_admin_write)])
async def remove_node_permanently(node_id: str) -> dict[str, Any]:
    """Delete a disconnected/revoked enrollment from the proxy.

    Never touch Docker or delete models on the remote computer: it could be
    an untrusted friend's host. A running node loses access immediately.
    """
    _setup()
    async with _registry_lock:
        conn = _connections.pop(node_id, None)
        with _db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id FROM ComputeNodes WHERE id=?", (node_id,)).fetchone()
            if not row:
                raise HTTPException(404, "Worker not found")
            db.execute("DELETE FROM ComputeNodes WHERE id=?", (node_id,))
            db.execute("DELETE FROM ComputeOperations WHERE node_id=?", (node_id,))
            db.execute("DELETE FROM ComputeEvents WHERE node_id=?", (node_id,))
            db.execute("DELETE FROM ComputeInferenceAttempts WHERE node_id=?", (node_id,))
        with _reservation_lock:
            pending=_parallel_pending.pop(node_id,None)
            tokens=[_reservations.pop(node_id,None),_prefetch_reservations.pop(node_id,None),
                    *list(_parallel_reservations.pop(node_id,{}))]
            if pending is not None:
                tokens.append(pending[0])
            for token in tokens:
                _started_reservations.pop(token,None)
        if conn:
            try:
                await conn.ws.close(code=1008)
            except Exception:
                pass
    return {"removed": True, "node_id": node_id,
            "remote_container_untouched": True}


@router.get("/admin/api/compute/catalog", dependencies=[Depends(core.verify_admin)])
async def catalog() -> dict[str, Any]:
    _setup()
    return {"models": CATALOG, "built_in": list(BUILTIN_CATALOG)}


@router.post("/admin/api/compute/catalog/inspect", dependencies=[Depends(require_admin_write)])
async def inspect_custom_model(request: Request) -> dict[str, Any]:
    """Resolve the canonical GGUF metadata using a FIXED Hugging Face host.

    This does not download weights, execute remote code or approve a model.
    """
    data = await request.json()
    source = data.get("source") if isinstance(data, dict) else None
    try:
        return await lookup_gguf_models(source)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/admin/api/compute/catalog/custom", dependencies=[Depends(require_admin_write)])
async def add_custom_model(request: Request) -> dict[str, Any]:
    """Pin a model and optionally schedule CPU self-tests across workers.

    Model name, expected SHA and size are independently looked up, never
    trusted from the browser or arbitrary URLs.
    """
    data = await request.json()
    if not isinstance(data, dict):
        raise HTTPException(400, "Expected a model definition")
    source, filename = data.get("source"), data.get("file")
    if not isinstance(filename, str) or len(filename) > 240:
        raise HTTPException(400, "Choose a GGUF file from the inspection results")
    try:
        inspection = await lookup_gguf_models(source)
        definition = next((v for v in inspection["files"] if v["file"] == filename), None)
        if not definition:
            raise ValueError("Selected GGUF file is no longer available")
        custom_name = data.get("name")
        if custom_name is not None:
            definition["name"] = custom_name
        ctx = data.get("ctx", 4096)
        definition["ctx"] = ctx
        model_id = data.get("id") or (
            "custom-" + hashlib.sha256(
                (definition["repo"] + "/" + filename + "@" + definition["revision"]).encode()
            ).hexdigest()[:16]
        )
        definition = validate_model_entry(model_id, definition)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if type(data.get("enable", True)) is not bool:
        raise HTTPException(400, "enable must be boolean")
    _setup()
    with _db() as db:
        db.execute("BEGIN IMMEDIATE")
        if len(CATALOG) >= MAX_CATALOG_MODELS:
            raise HTTPException(409, "Maximum number of catalog models reached")
        if model_id in CATALOG:
            raise HTTPException(409, "Model ID already exists; choose a different ID")
        now = int(time.time())
        db.execute(
            "INSERT INTO ComputeCustomModels(id,definition_json,added_at) VALUES(?,?,?)",
            (model_id, json.dumps(definition), now),
        )
        row = db.execute("SELECT revision,models_json FROM ComputePolicy WHERE id=1").fetchone()
        selected = json.loads(row["models_json"])
        if data.get("enable", True) and model_id not in selected:
            selected.append(model_id)
        db.execute("UPDATE ComputePolicy SET revision=?,models_json=?,updated_at=? WHERE id=1",
                   (int(row["revision"]) + 1, json.dumps(selected), now))
    _setup()
    for conn in list(_connections.values()):
        try:
            await _send_node_policy(conn)
        except Exception:
            pass
    return {"id": model_id, "definition": definition,
            "enabled": model_id in _model_policy()["models"]}


@router.delete("/admin/api/compute/catalog/custom/{model_id}", dependencies=[Depends(require_admin_write)])
async def remove_custom_model(model_id: str) -> dict[str, Any]:
    """Remove an admin-added catalog entry, keeping cached GGUF data untouched."""
    _setup()
    if model_id in BUILTIN_CATALOG:
        raise HTTPException(400, "Bundled models cannot be deleted")
    with _db() as db:
        db.execute("BEGIN IMMEDIATE")
        deleted = db.execute("DELETE FROM ComputeCustomModels WHERE id=?", (model_id,))
        if not deleted.rowcount:
            raise HTTPException(404, "Custom model not found")
        row = db.execute("SELECT revision,models_json FROM ComputePolicy WHERE id=1").fetchone()
        selected = [m for m in json.loads(row["models_json"]) if m != model_id]
        db.execute("UPDATE ComputePolicy SET revision=?,models_json=?,updated_at=? WHERE id=1",
                   (int(row["revision"]) + 1, json.dumps(selected), int(time.time())))
    _setup()
    for conn in list(_connections.values()):
        try:
            await _send_node_policy(conn)
        except Exception:
            pass
    return {"removed": True, "id": model_id, "cached_weights_preserved": True}


@router.get("/admin/api/compute/model-policy", dependencies=[Depends(core.verify_admin)])
async def read_model_policy() -> dict[str, Any]:
    return _model_policy()


@router.post("/admin/api/compute/model-policy", dependencies=[Depends(require_admin_write)])
async def change_model_policy(request: Request) -> dict[str, Any]:
    data = await request.json()
    selected = data.get("models") if isinstance(data, dict) else None
    _setup()
    if (not isinstance(selected, list) or len(selected) > len(CATALOG)
            or any(not isinstance(mid, str) or mid not in CATALOG for mid in selected)
            or len(set(selected)) != len(selected)):
        raise HTTPException(400, "models must be unique entries from the approved catalog")
    # Every save increases revision, allowing an explicit re-test without
    # shipping an untrusted URL or arbitrary command to remote computers.
    _setup()
    with _db() as db:
        row = db.execute("SELECT revision FROM ComputePolicy WHERE id=1").fetchone()
        version = int(row["revision"]) + 1
        db.execute("UPDATE ComputePolicy SET revision=?,models_json=?,updated_at=? WHERE id=1",
                   (version, json.dumps(selected), int(time.time())))
    policy = {"type": "policy", "revision": version, "models": selected}
    for conn in list(_connections.values()):
        try:
            await _send_node_policy(conn)
        except Exception:
            pass  # The worker receives the latest policy on its next WSS reconnect.
    return policy


@router.get("/admin/api/compute/timeout", dependencies=[Depends(core.verify_admin)])
async def timeout_settings():
    return {"wait_seconds":_wait_timeout(),"maximum_seconds":600,"heartbeat_seconds":_HEARTBEAT_SECONDS}


@router.post("/admin/api/compute/timeout", dependencies=[Depends(require_admin_write)])
async def update_timeout(request: Request):
    data=await request.json()
    value=data.get("wait_seconds") if isinstance(data,dict) else None
    if type(value) is not int or not 0<=value<=600:
        raise HTTPException(400,"wait_seconds must be an integer from 0 to 600")
    import copy
    with core.config_lock:
        updated=copy.deepcopy(core.config_data)
        updated["compute_queue_wait_seconds"]=value
        core.save_config(updated)
    return await timeout_settings()


@router.get("/admin/api/compute/admission", dependencies=[Depends(core.verify_admin)])
async def admission_settings():
    return {"mode":admission_mode()}


@router.post("/admin/api/compute/admission", dependencies=[Depends(require_admin_write)])
async def update_admission(request: Request):
    data=await request.json()
    mode=data.get("mode") if isinstance(data,dict) else None
    if mode not in ("off","shadow","enforce"):
        raise HTTPException(400,"mode must be off, shadow or enforce")
    import copy
    with core.config_lock:
        updated=copy.deepcopy(core.config_data)
        updated["compute_admission_mode"]=mode
        core.save_config(updated)
    return {"mode":admission_mode()}


@router.get("/admin/api/compute/concurrency", dependencies=[Depends(core.verify_admin)])
async def concurrency_settings():
    return {"mode":concurrency_mode()}


@router.post("/admin/api/compute/concurrency", dependencies=[Depends(require_admin_write)])
async def update_concurrency(request: Request):
    data=await request.json()
    mode=data.get("mode") if isinstance(data,dict) else None
    if mode not in ("auto","off"):
        raise HTTPException(400,"mode must be auto or off")
    import copy
    with core.config_lock:
        updated=copy.deepcopy(core.config_data)
        updated["compute_concurrency_mode"]=mode
        core.save_config(updated)
    # Admission consults this config on every decision. Existing leases drain;
    # disabling does not terminate a user's already-dispatched inference.
    return {"mode":concurrency_mode()}


@router.get("/admin/api/compute/placement", dependencies=[Depends(core.verify_admin)])
async def placement_settings() -> dict[str, str]:
    return {"mode": _placement_mode()}


@router.post("/admin/api/compute/placement", dependencies=[Depends(require_admin_write)])
async def update_placement(request: Request) -> dict[str, str]:
    data = await request.json()
    mode = data.get("mode") if isinstance(data, dict) else None
    if mode not in ("manual", "auto"):
        raise HTTPException(400, "mode must be manual or auto")
    _setup()
    with _db() as db:
        db.execute("UPDATE ComputeSettings SET placement_mode=? WHERE id=1", (mode,))
    for conn in list(_connections.values()):
        try:
            await _send_node_policy(conn)
        except Exception:
            pass
    return {"mode": mode}


@router.post("/admin/api/compute/nodes/{node_id}/operations", dependencies=[Depends(require_admin_write)])
async def start_operation(node_id: str, request: Request):
    data = await request.json()
    action = str(data.get("action") or "")
    model = str(data.get("model") or "")
    _setup()
    if action not in ("install", "load", "unload", "delete", "test") or model not in CATALOG:
        raise HTTPException(400, "Invalid model or operation")
    if node_id not in _connections:
        raise HTTPException(409, "Node is offline")
    operation = uuid.uuid4().hex
    now = int(time.time())
    with _db() as db:
        db.execute("INSERT INTO ComputeOperations(id,node_id,action,status,created_at,updated_at) VALUES (?,?,?,?,?,?)",
                   (operation, node_id, action, "pending", now, now))

    async def run():
        try:
            await _dispatch(node_id, {"type": "command", "action": action, "model": model}, timeout=7200)
            state, detail = "succeeded", ""
        except Exception as exc:
            state, detail = "failed", str(exc)[:500]
        with _db() as db:
            db.execute("UPDATE ComputeOperations SET status=?,detail=?,updated_at=? WHERE id=?",
                       (state, detail, int(time.time()), operation))
        _event(node_id, "operation_succeeded" if state == "succeeded"
               else "operation_failed", model=model, detail=action)

    _event(node_id, "operation_started", model=model, detail=action)
    asyncio.create_task(run())
    return {"id": operation, "status": "pending"}


@router.get("/admin/api/compute/operations/{op_id}", dependencies=[Depends(core.verify_admin)])
async def operation_status(op_id: str):
    _setup()
    with _db() as db:
        row = db.execute("SELECT * FROM ComputeOperations WHERE id=?", (op_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Operation not found")
    return dict(row)


@router.get("/admin/compute-nodes", response_class=HTMLResponse, dependencies=[Depends(core.verify_admin)])
async def admin_page(request: Request):
    _setup()
    with _db() as db:
        rows = db.execute("SELECT * FROM ComputeNodes ORDER BY created_at DESC").fetchall()
    global_policy = _model_policy()
    mode = _placement_mode()
    return core.templates.TemplateResponse(
        request, "compute_nodes.html",
        {"nodes": [_public_node(dict(r)) for r in rows], "catalog": CATALOG,
         "built_in_models": frozenset(BUILTIN_CATALOG),
         "policy": global_policy, "placement_mode": mode,
         "concurrency_mode":concurrency_mode(),
         "queue_wait_seconds":_wait_timeout(),
         "assignments": {r["id"]: _node_policy(r["id"], global_policy)["models"] for r in rows},
         "recommendations": {r["id"]: model_recommendations(dict(r)) for r in rows}},
    )


async def _smart_preload_once():
    """Warm at most one useful model, without competing with an existing user queue."""
    now = time.monotonic()
    work_seconds = min(15, int(_wait_timeout() / 4))
    if work_seconds < 4:
        return
    with _reservation_lock:
        if _queue_waiters:
            return
    policy = _model_policy()
    approved = set(policy["models"])
    for model in list(_smart_preload_demand):
        if model not in approved or now - _smart_preload_demand[model] > 1800:
            _smart_preload_demand.pop(model, None)
    for model in list(_smart_preload_attempts):
        if now - _smart_preload_attempts[model] > 300:
            _smart_preload_attempts.pop(model, None)
    rows = []
    any_ready = False
    for node_id, conn in list(_connections.items()):
        if conn.closed or now - conn.last_telemetry_at > 30:
            continue
        row = _record(node_id)
        if not row or row["revoked"] or not row["allow_private"]:
            continue
        public = _public_node(row)
        models = public["models"]
        residents = [r["model"] for r in models["loaded_models"] if r["ready"]]
        any_ready |= bool(residents or models.get("ready"))
        rows.append((node_id, conn, models, public["hardware"], residents))
    globally_warm = {mid for _, _, _, _, residents in rows for mid in residents}
    targets = sorted(_smart_preload_demand, key=_smart_preload_demand.get, reverse=True)
    if not any_ready:
        # Cold startup fallback: the smallest approved model with proven
        # installation/capability minimizes unrequested CPU and RAM work.
        targets += sorted((m for m in approved if m in CATALOG and m not in targets),
                          key=lambda m: CATALOG[m]["size"])
    for mid in targets:
        if (mid not in approved or mid not in CATALOG or mid in globally_warm
                or mid in _smart_preload_attempts or CATALOG[mid]["ctx"] > 4096):
            continue
        for node_id, conn, models, hw, residents in rows:
            estimate = (models["capabilities"].get(mid, {}).get("benchmark", {})
                        .get("load_seconds"))
            spare_warm = {m for other_id, _, state, _, warm in rows
                          if other_id != node_id and not state.get("busy")
                          and not state.get("running_tasks")
                          and not _node_reserved(other_id)
                          for m in warm}
            ram_plan=_ram_plan(conn,mid,now)
            if (not conn.smart_preload_capable or models.get("busy")
                    or _worker_blocked(conn,{"model":mid},now)
                    or (ram_plan and ram_plan.get("state")!="cold")
                    or not estimate or estimate > work_seconds / 2
                    or not set(residents).issubset(spare_warm)
                    or models.get("running_tasks") or models["max_loaded_models"] <= 1
                    or len(residents) >= models["max_loaded_models"]
                    or mid not in models["installed"]
                    or models["capabilities"].get(mid, {}).get("status") != "supported"
                    or mid not in _node_policy(node_id, policy)["models"]
                    or hw.get("memory_available_bytes", 0) <= CATALOG[mid]["size"]):
                continue
            with _reservation_lock:
                if _queue_waiters:
                    return
                if _node_reserved(node_id):
                    continue
            # _dispatch reserves immediately, so no work can jump an already
            # queued real request. A new demand arriving during warmup may wait.
            _smart_preload_attempts[mid] = now
            try:
                await _dispatch(node_id, {"type": "command", "action": "smart_preload",
                                          "model": mid, "timeout_seconds": work_seconds},
                                timeout=work_seconds + 10, idle_only=True)
            except Exception:
                logging.getLogger(__name__).debug("Compute smart preload skipped or failed")
            return


async def _smart_preload_loop():
    while True:
        await asyncio.sleep(30)
        try:
            await _smart_preload_once()
        except Exception:
            logging.getLogger(__name__).exception("Compute smart preload check failed")


async def _auto_calibrate_once():
    """One bounded calibration on an idle trusted worker; never cold-load."""
    if concurrency_mode()!="auto" or _wait_timeout()<CALIBRATION_BUDGET+5:
        return
    now=time.monotonic()
    with _reservation_lock:
        if _queue_waiters:
            return
    for node in list(_calibration_attempts):
        if now-_calibration_attempts[node]>=CALIBRATION_TTL:
            _calibration_attempts.pop(node,None)
    for node_id,conn in list(_connections.items()):
        if (not getattr(conn,"auto_concurrency",False) or conn.closed
                or now-conn.last_telemetry_at>30 or node_id in _calibration_attempts
                or len(conn.parallel_ready_models)<2 or now-conn.connected_at<60):
            continue
        row=_record(node_id)
        if not row or row["revoked"] or not row["allow_private"]:
            continue
        state=_public_node(row)
        models=state["models"]
        if models.get("busy") or models.get("running_tasks"):
            continue
        # Favor cheap, already validated warm models; preserve recent user
        # demand. Bound calibration to ~20 seconds, avoid slow model pairs.
        rates={}
        for mid in conn.parallel_ready_models:
            bench=models.get("capabilities",{}).get(mid,{})
            rate=bench.get("benchmark",{}).get("generation_tps")
            if (bench.get("status")=="supported" and type(rate) in (int,float)
                    and math.isfinite(rate) and rate>0
                    and now-_smart_preload_demand.get(mid,-1e10)>120):
                rates[mid]=rate
        if len(rates)<2:
            continue
        from itertools import combinations
        eligible_pairs=[]
        for pair in combinations(sorted(rates),2):
            expected=2*CALIBRATION_ROUNDS*CALIBRATION_TOKENS*sum(1/rates[m] for m in pair)
            if expected<=CALIBRATION_BUDGET*.65:
                eligible_pairs.append((pair,expected))
        if not eligible_pairs:
            continue
        preferred=tuple(conn.calibration["models"]) if conn.calibration and conn.calibration["approved"] else ()
        pair=min(eligible_pairs,key=lambda entry:(
            0 if entry[0]==preferred else 1,
            conn.calibration_tried.get(entry[0],-1e10),entry[1],entry[0]))[0]
        if len(conn.calibration_tried)>=100:
            conn.calibration_tried.clear()
        with _reservation_lock:
            if _queue_waiters:
                return
            if _node_reserved(node_id):
                continue
        _calibration_attempts[node_id]=now
        conn.calibration_tried[pair]=now
        try:
            reply=await _dispatch(node_id,{"type":"command","action":"calibrate_concurrency",
                                           "model":pair[0],"models":list(pair)},
                                  timeout=CALIBRATION_BUDGET+40,idle_only=True)
            result=evaluate_concurrency(reply.get("calibration"),pair,state["hardware"]["memory_limit_bytes"])
            if _connections.get(node_id) is conn:
                conn.calibration=result
                conn.calibration_until=time.monotonic()+CALIBRATION_TTL
                _event(node_id,"concurrency_calibration",status="ok" if result and result["approved"] else "info",
                       detail=("approved" if result and result["approved"] else "sequential")
                              + (" gain="+str(result["minimum_gain"]) if result else " invalid_sample"))
        except Exception:
            if _connections.get(node_id) is conn:
                conn.calibration=None
            logging.getLogger(__name__).debug("Compute concurrency calibration skipped or failed")
        return


async def _auto_calibrate_loop():
    while True:
        await asyncio.sleep(30)
        try:
            await _auto_calibrate_once()
        except Exception:
            logging.getLogger(__name__).exception("Compute concurrency calibration check failed")


async def _start_auto_calibration():
    global _calibration_task
    if _calibration_task is None or _calibration_task.done():
        _calibration_task=asyncio.create_task(_auto_calibrate_loop())


async def _stop_auto_calibration():
    global _calibration_task
    if _calibration_task is not None:
        _calibration_task.cancel()
        await asyncio.gather(_calibration_task,return_exceptions=True)
        _calibration_task=None


async def _start_smart_preload():
    global _smart_preload_task
    if os.getenv("AIPROXY_COMPUTE_SMART_PRELOAD", "1") != "1":
        return
    if _smart_preload_task is None or _smart_preload_task.done():
        _smart_preload_task = asyncio.create_task(_smart_preload_loop())


async def _stop_smart_preload():
    global _smart_preload_task
    if _smart_preload_task is not None:
        _smart_preload_task.cancel()
        await asyncio.gather(_smart_preload_task, return_exceptions=True)
        _smart_preload_task = None


def install(app):
    global _installed
    if not _installed:
        _setup()
        app.include_router(router)
        app.router.on_startup.append(_start_worker_release_watch)
        app.router.on_shutdown.append(_stop_worker_release_watch)
        app.router.on_startup.append(_start_smart_preload)
        app.router.on_shutdown.append(_stop_smart_preload)
        app.router.on_startup.append(_start_auto_calibration)
        app.router.on_shutdown.append(_stop_auto_calibration)
        _installed = True
