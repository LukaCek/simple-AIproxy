"""Passive provider health. No network probes or routing decisions.

One observation per cloud ProviderAttempts row or dispatched ComputeInferenceAttempts
row. Never join raw prompts/errors/output or use an HTTP 200 alone as success.
"""
from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
import json
import logging
import math
import re
import sqlite3
import time
from typing import Any

from fastapi import Depends, HTTPException, Query
from fastapi.responses import JSONResponse

WINDOWS = (1, 24, 168, 720)
HALF_LIFE_HOURS = 24
MIN_WEIGHT = 10.0
MAX_ROWS = 50000
REFRESH_SECONDS = 15
STALE_SECONDS = 45
CATEGORIES = ("success", "failed", "rate_limited", "access_denied",
              "model_unavailable", "uncertain", "cancelled", "skipped",
              "request_rejected", "unknown", "running")
NEGATIVE = frozenset(("failed", "rate_limited", "access_denied",
                      "model_unavailable", "uncertain"))
ELIGIBLE = NEGATIVE | {"success"}


def classify_attempt(action, status, health_category=None):
    """Historical rows lack a structured cause for generic exceptions/404s."""
    if action in ("privacy_skip", "preflight_skip", "cooldown_skip", "compute_queue_skip", "reasoning_skip"):
        return "skipped"
    if action == "stream_cancelled":
        return "cancelled"
    if action in ("stream_error", "invalid_response"):
        return "failed"
    if action == "uncertain_no_retry":
        return "uncertain"
    if action == "success":
        return "success" if type(status) is int and 200 <= status < 300 else "unknown"
    if action == "fallback_exception":
        # Only typed transport exceptions from new instrumented paths qualify.
        return "failed" if health_category in ("network","timeout") else "unknown"
    if action not in ("fallback", "returned_error", "retry_sanitized"):
        return "unknown"
    if status == 429:
        return "rate_limited"
    if status in (401, 403):
        return "access_denied"
    if status == 410:
        return "model_unavailable"
    if status in (400, 404, 409, 413, 422) or action == "retry_sanitized":
        return "request_rejected" if status != 404 else "unknown"
    if status in (408, 500, 502, 503, 504):
        return "failed"
    return "unknown"


def epoch(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) if math.isfinite(value) else None
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=parsed.tzinfo or timezone.utc).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def iso(value):
    return datetime.fromtimestamp(value, timezone.utc).replace(tzinfo=None).isoformat()


def metric(value):
    return float(value) if type(value) in (int, float) and 0 <= value <= 7*86400000 else None


def label(value, limit=160):
    # Configured identifiers only; protect against accidental token-like names.
    value = str(value or "")[:limit]
    value = re.sub(r"(?i)(bearer|api[_-]?key|token|password|secret|authorization)\s*[:=]\s*[^\s,;]+",
                   r"\1=[REDACTED]", value)
    return re.sub(r"(?:sk-|ghp_|gho_|github_pat_)[A-Za-z0-9_-]{8,}", "[REDACTED]", value)


def summary(records, now, hours):
    counts = dict.fromkeys(CATEGORIES, 0)
    weighted = Counter()
    latency = []
    first_response = []
    first_output = []
    last = last_success = last_scored = None
    cutoff = now-hours*3600
    for row in records:
        at = row["at"]
        if at < cutoff or at > now:
            continue
        kind = row["kind"]
        counts[kind] += 1
        if kind in ELIGIBLE:
            weighted[kind] += 2 ** (-(now-at)/(HALF_LIFE_HOURS*3600))
            last_scored = max(last_scored or at, at)
        last = max(last or at, at)
        if kind == "success":
            last_success = max(last_success or at, at)
            for dest, key in ((latency,"elapsed_ms"), (first_response,"first_response_ms"),
                              (first_output,"first_output_ms")):
                v = metric(row.get(key))
                if v is not None:
                    dest.append(v)
    eligible = sum(counts[k] for k in ELIGIBLE)
    weight = sum(weighted.values())
    # Prior Beta(2,2), fractional observations decay by elapsed wall time.
    score = round(100*(weighted["success"]+2)/(weight+4), 1) if weight >= MIN_WEIGHT else None
    confidence = ("insufficient" if score is None else
                  "high" if weight >= 50 else "medium" if weight >= 20 else "low")
    def latency_stats(values):
        values.sort()
        def q(p):
            return round(values[max(0,math.ceil(len(values)*p)-1)],1) if values else None
        return {"samples":len(values), "p50_ms":q(.5), "p95_ms":q(.95) if len(values)>=20 else None}
    return {"score":score,"confidence":confidence,"effective_attempts":round(weight,2),
            "counts":counts,"total":sum(counts.values()),"scored_attempts":eligible,
            "raw_success_rate":round(100*counts["success"]/eligible,1) if eligible else None,
            "last_observation_at":last,"last_scored_at":last_scored,"last_success_at":last_success,
            "stale":last_scored is None or now-last_scored>86400,
            "latency": {"total":latency_stats(latency),"first_response":latency_stats(first_response),
                        "first_output":latency_stats(first_output)}}


def install_indexes(db):
    columns={row[1] for row in db.execute("PRAGMA table_info(ProviderAttempts)")}
    if "health_category" not in columns:
        db.execute("ALTER TABLE ProviderAttempts ADD COLUMN health_category TEXT")
    db.execute("CREATE INDEX IF NOT EXISTS idx_provider_attempts_health_time ON ProviderAttempts(created_at)")
    log_columns={row[1] for row in db.execute("PRAGMA table_info(Logs)")}
    if {"request_id","provider_name","provider_model"} <= log_columns:
        db.execute("CREATE INDEX IF NOT EXISTS idx_logs_health_request ON Logs(request_id,provider_name,provider_model)")
    elif "request_id" in log_columns:
        db.execute("CREATE INDEX IF NOT EXISTS idx_logs_health_legacy_request ON Logs(request_id)")


def _table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _limited(db, sql, params):
    rows = db.execute(sql, (*params, MAX_ROWS+1)).fetchall()
    return rows[:MAX_ROWS], len(rows)>MAX_ROWS


def _read_records(db, now, inventory, workers, active, captured_at):
    records = defaultdict(list)
    cutoff = now-720*3600
    log_columns={row[1] for row in db.execute("PRAGMA table_info(Logs)")}
    has_timing={"request_id","provider_name","provider_model","status_code",
                "stream_outcome","first_response_at"} <= log_columns
    # Fixed SQL fragment selected by schema, never from input.
    timing_sql = """CASE WHEN a.action='success' AND
                 (SELECT COUNT(*) FROM ProviderAttempts b WHERE b.request_id=a.request_id
                  AND b.provider_name=a.provider_name AND b.provider_model=a.provider_model
                  AND b.action='success')=1 AND
                 (SELECT COUNT(*) FROM Logs l WHERE l.request_id=a.request_id
                  AND l.provider_name=a.provider_name AND l.provider_model=a.provider_model
                  AND l.status_code=200 AND l.stream_outcome='completed')=1
                 THEN (SELECT l.first_response_at FROM Logs l WHERE l.request_id=a.request_id
                  AND l.provider_name=a.provider_name AND l.provider_model=a.provider_model
                  AND l.status_code=200 AND l.stream_outcome='completed')
                 ELSE NULL END""" if has_timing else "NULL"
    cloud, cloud_cut = _limited(db, """
        SELECT a.id,a.provider_name,a.provider_model,a.created_at,a.started_at,
               a.action,a.status_code,a.total_ms,a.health_category,
               """+timing_sql+""" AS first_response_at
        FROM ProviderAttempts a WHERE a.created_at>=?
        AND a.provider_name NOT LIKE 'compute-%'
        ORDER BY a.created_at DESC,a.id DESC LIMIT ?
    """, (iso(cutoff),))
    for row in cloud:
        at=epoch(row["created_at"])
        if at is None or not cutoff<=at<=now or not row["provider_name"] or not row["provider_model"]:
            continue
        name, model = row["provider_name"], row["provider_model"]
        start, first = epoch(row["started_at"]),epoch(row["first_response_at"])
        first_ms = (first-start)*1000 if start is not None and first is not None and first>=start else None
        total = metric(row["total_ms"])
        if total is not None and first_ms is not None and first_ms > total+1000:
            first_ms = None
        records[("provider",name,model)].append({"at":at,"kind":classify_attempt(row["action"],row["status_code"],row["health_category"]),
                                                "elapsed_ms":total,"first_response_ms":first_ms})
    compute_cut = False
    compute_present = _table(db, "ComputeInferenceAttempts")
    if compute_present:
        local, compute_cut = _limited(db, """
            SELECT id,node_id,model,started_at,finished_at,outcome,
                   first_byte_ms,first_output_ms,elapsed_ms
            FROM ComputeInferenceAttempts WHERE started_at>=?
            ORDER BY started_at DESC,id DESC LIMIT ?
        """,(cutoff,))
        for row in local:
            # Full UUID, not truncated routing display name. Never count the
            # corresponding ProviderAttempts row again (including historical).
            at=epoch(row["finished_at"]) or epoch(row["started_at"])
            if at is None or not cutoff<=at<=now:
                continue
            raw=row["outcome"]
            kind={"succeeded":"success","failed":"failed","uncertain":"uncertain",
                  "cancelled":"cancelled"}.get(raw,"unknown")
            if raw=="running":
                kind="running" if row["id"] in active or row["started_at"]>=captured_at-5 else "uncertain"
            records[("worker",row["node_id"],row["model"])].append(
                {"at":at,"kind":kind,"elapsed_ms":row["elapsed_ms"],
                 "first_response_ms":row["first_byte_ms"],"first_output_ms":row["first_output_ms"]})
    for name, info in inventory.items():
        for model in info["models"]:
            records.setdefault(("provider",name,model),[])
    for node, info in workers.items():
        for model in info["models"]:
            records.setdefault(("worker",node,model),[])
    return records, {"cloud_truncated":cloud_cut,"compute_truncated":compute_cut,
                     "compute_audit_available":compute_present,
                     "cloud_rows":len(cloud),"cloud_timing_schema_available":has_timing}


def build_snapshot(path, inventory, online, active, catalog, captured_at):
    # SQLite reads only on a background thread, no write or upstream I/O.
    now=time.time()
    with closing(sqlite3.connect(str(path),timeout=1)) as db:
        db.row_factory=sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        workers={}
        if _table(db,"ComputeNodes"):
            for row in db.execute("SELECT id,name,revoked,models_json FROM ComputeNodes"):
                try:
                    state=json.loads(row["models_json"])
                    if not isinstance(state,dict):
                        state={}
                except (TypeError,ValueError):
                    state={}
                caps=state.get("capabilities")
                models={m for m in catalog if isinstance(caps,dict) and m in caps}
                if isinstance(state.get("active"),str) and state["active"] in catalog:
                    models.add(state["active"])
                workers[row["id"]]={"name":row["name"],"models":models,
                                    "availability":"revoked" if row["revoked"] else
                                    "offline" if row["id"] not in online else
                                    "online" if state.get("ready") is True else "online_not_ready"}
        records,coverage=_read_records(db,now,inventory,workers,active,captured_at)
    groups=defaultdict(list)
    for name in inventory:
        groups[("provider",name)]
    for node in workers:
        groups[("worker",node)]
    for (kind,name,model),rows in records.items():
        groups[(kind,name)].append((model,rows))
    windows={}
    for hours in WINDOWS:
        result=[]
        for (kind,name),models in groups.items():
            info=inventory.get(name,{}) if kind=="provider" else workers.get(name,{})
            present=bool(info)
            entries=[]
            for model,rows in models:
                is_configured=model in info.get("models",())
                availability=info.get("availability","not_configured")
                if present and not is_configured:
                    availability="not_configured"
                elif kind=="provider" and availability=="configured":
                    availability=info.get("cooldowns",{}).get(model,"configured")
                entries.append({"model":label(model),"configured":is_configured,
                                "availability":availability,**summary(rows,now,hours)})
            # Provider roll-up reflects actual traffic mix, not an unweighted
            # average of the scores of individual models.
            combined=[row for _,rows in models for row in rows]
            entries.sort(key=lambda x:(not x["configured"],x["model"]))
            availability=info.get("availability","not_configured")
            if kind=="provider" and availability=="configured":
                cooldowns=info.get("cooldowns",{})
                if cooldowns:
                    availability="all_models_cooldown" if set(cooldowns)==set(info.get("models",())) else "some_models_cooldown"
            result.append({"type":kind,"id":label(name),"name":label(info.get("name",name)),
                           "configured":present,"availability":availability,
                           "models":entries,**summary(combined,now,hours)})
        result.sort(key=lambda x:(not x["configured"],x["type"],x["name"]))
        windows[hours]=result
    return {"generated_at":now,"windows":windows,"coverage":coverage}


class HealthService:
    def __init__(self, core, compute):
        self.core,self.compute=core,compute
        self.snapshot=None
        self.path=None
        self.task=None
        self.refresh_failed=False

    async def refresh(self):
        core,compute=self.core,self.compute
        # Capture mutable registry state in the proxy event loop. Only safe
        # identity/model metadata crosses into the analytics thread.
        with core.config_lock:
            inventory={}
            for p in core.config_data.get("providers",[]):
                if not isinstance(p,dict) or not isinstance(p.get("name"),str) or not p["name"]:
                    continue
                models={m for m in p.get("models",[]) if isinstance(m,str) and m} if isinstance(p.get("models"),list) else set()
                name=p["name"]
                availability=("needs_reauth" if p.get("oauth") and not core.oauth_provider_connected(p) else "configured")
                cooldowns={}
                for m in models:
                    endpoint={"name":name,"model":m}
                    if core.provider_cooldown_remaining(endpoint,scope=core.FREE_POOL_UNAVAILABLE_SCOPE)>0:
                        cooldowns[m]="model_cooldown"
                    elif core.provider_cooldown_remaining(endpoint)>0:
                        cooldowns[m]="cooldown"
                inventory[name]={"models":models,"availability":availability,"cooldowns":cooldowns}
        online={node for node,conn in compute._connections.items() if not getattr(conn,"closed",False)}
        active=set(compute._active_inference_attempts)
        path=str(core.DB_PATH)
        self.snapshot=await asyncio.to_thread(build_snapshot,path,inventory,online,active,
                                               set(compute.CATALOG),time.time())
        self.path=path
        self.refresh_failed=False

    async def loop(self):
        while True:
            try:
                await self.refresh()
            except Exception:
                self.refresh_failed=True
                logging.getLogger(__name__).warning("Provider health refresh failed")
            await asyncio.sleep(REFRESH_SECONDS)

    async def start(self):
        if self.task is None or self.task.done():
            self.snapshot=None
            self.task=asyncio.create_task(self.loop())

    async def stop(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task,return_exceptions=True)
            self.task=None
        self.snapshot=None

    def read(self,hours=24,provider="",offset=0,limit=20):
        if type(hours) is not int or hours not in WINDOWS:
            raise ValueError("hours must be 1, 24, 168 or 720")
        if type(offset) is not int or not 0<=offset<=10000 or type(limit) is not int or not 1<=limit<=50:
            raise ValueError("Invalid pagination")
        if not isinstance(provider,str) or len(provider)>160:
            raise ValueError("Invalid provider filter")
        snap=self.snapshot
        if snap is None or self.path!=str(self.core.DB_PATH):
            return {"status":"warming_up","mode":"observe_only","providers":[]}
        age=max(0,time.time()-snap["generated_at"])
        rows=[r for r in snap["windows"][hours] if not provider or r["id"]==provider]
        # Overview only; detailed model rows require an exact provider ID.
        items=[]
        for r in rows[offset:offset+limit]:
            item={k:v for k,v in r.items() if k!="models"}
            item["model_count"]=len(r["models"])
            if provider:
                item["models"]=r["models"][:100]
                item["models_truncated"]=len(r["models"])>100
            items.append(item)
        return {"status":"stale" if age>STALE_SECONDS or self.refresh_failed else "ok",
                "mode":"observe_only","generated_at":snap["generated_at"],"age_seconds":round(age,1),
                "window_hours":hours,"half_life_hours":HALF_LIFE_HOURS,
                "min_effective_attempts":MIN_WEIGHT,"coverage":snap["coverage"],
                "providers":items,"total_providers":len(rows),
                "next_offset":offset+limit if offset+limit<len(rows) else None,
                "notes":["Historical success reflects the proxy's recorded outcome, not verified semantic quality.",
                         "Cloud first response can include protocol headers or a synthetic role frame; not TTFT.",
                         "Worker first output is measured separately. Legacy worker attempts, direct admin provider tests, audio and background jobs are excluded.",
                         "Availability is a separate snapshot; configured does not mean a live probe succeeded.",
                         "Unknown causes, client rejections, skips and cancellations do not enter the score."]}


_service=None


def install(core,compute):
    global _service
    if _service is not None:
        return
    _service=HealthService(core,compute)
    core.app.router.on_startup.append(_service.start)
    core.app.router.on_shutdown.append(_service.stop)

    @core.app.get("/admin/api/provider-health",dependencies=[Depends(core.verify_admin)])
    async def provider_health(hours:int=Query(24),provider:str=Query("",max_length=160),
                              offset:int=Query(0,ge=0,le=10000),limit:int=Query(20,ge=1,le=50)):
        try:
            result=_service.read(hours,provider,offset,limit)
        except ValueError as exc:
            raise HTTPException(400,str(exc)) from exc
        return JSONResponse(result,headers={"Cache-Control":"no-store"})


def read(hours=24,provider="",offset=0,limit=20):
    if _service is None:
        return {"status":"warming_up","mode":"observe_only","providers":[]}
    return _service.read(hours,provider,offset,limit)
