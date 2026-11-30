"""Shadow-only circuit breaker. It cannot grant or deny real requests.

A ticket represents a hypothetical admission. Outcomes of would-block traffic
are deliberately ignored by the simulated machine (but existing audit remains).
State lives in memory; bounded snapshots are persisted off the request path.
"""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
import json
import logging
import math
import os
import sqlite3
import time
from threading import RLock
from typing import Any

from fastapi import Depends, HTTPException, Query
from fastapi.responses import JSONResponse

import provider_health as health

MAX_KEYS = 4096
MAX_EVENTS = 2000
PROBE_LEASE = 3600
MAX_RETRY_AFTER = 7 * 86400
RETENTION = 30 * 86400
POLICY = {"rate_limited": (60, 900), "timeout": (30, 600),
          "failed": (20, 600), "model_unavailable": (300, 3600),
          "auth_required": (900, 900)}
log = logging.getLogger(__name__)


def retry_after(value, now):
    if not isinstance(value, str) or len(value) > 128:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            dt = parsedate_to_datetime(value)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            seconds = dt.timestamp() - now
        except (ValueError, TypeError, OverflowError, OSError):
            return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    # Guard against hostile or malformed effectively infinite headers.
    return min(seconds, MAX_RETRY_AFTER)


def response_hint(response):
    try:
        return response.headers.get("retry-after")
    except Exception:
        return None


def classify(action, status, category=None, error=None):
    kind = health.classify_attempt(action, status, category)
    if kind in ("cancelled","skipped","success"):
        return kind
    # Only structured allowlisted codes, never substring search of echoed text.
    err = {}
    if isinstance(error,str) and len(error)<=65536:
        try:
            data=json.loads(error)
            if isinstance(data,dict) and isinstance(data.get("error"),dict):
                err=data["error"]
        except (ValueError, TypeError, RecursionError):
            pass
    code=err.get("code") or err.get("type")
    if not isinstance(code,str):
        code=""
    if status in (400,404,410) and code in ("model_not_found","model_not_available","model_not_supported","unknown_model"):
        return "model_unavailable"
    if status in (401,403) and code in ("invalid_api_key","invalid_token","token_expired","invalid_grant","authentication_error"):
        return "auth_required"
    if category=="timeout" and kind=="failed" or status==408 and kind=="failed":
        return "timeout"
    return kind


@dataclass
class State:
    generation: int = 0
    phase: str = "closed"
    until: float = 0
    probe_until: float = 0
    reason: str = ""
    streak: int = 0
    touched: float = 0
    admitted: int = 0
    would_block: int = 0
    legacy_skips: int = 0
    probes: int = 0
    ignored_outcomes: int = 0


@dataclass(frozen=True)
class Ticket:
    key: tuple[str,str]
    state: State
    generation: int
    allowed: bool
    probe: bool
    started: float


class Engine:
    def __init__(self, clock=time.time):
        self.clock=clock
        self.lock=RLock()
        self.states={}
        self.events=deque(maxlen=MAX_EVENTS)
        self.dropped=0
        self.version=0

    def _event(self,key,state,reason,now):
        self.events.append({"provider":key[0],"model":key[1],"state":state.phase,
                            "reason":reason,"at":now,"generation":state.generation})
        self.version+=1

    def _get(self,key,now):
        s=self.states.get(key)
        if s is None:
            if len(self.states)>=MAX_KEYS:
                # Do not silently evict an active circuit to create room.
                evict=next((k for k,v in self.states.items() if v.phase=="closed" and now-v.touched>86400),None)
                if evict is None:
                    self.dropped+=1
                    return None
                del self.states[evict]
            s=self.states[key]=State(touched=now)
        s.touched=now
        return s

    def _advance(self,key,s,now):
        if s.phase=="open" and now>=s.until:
            s.phase="half_open"
            s.probe_until=0
            s.generation+=1
            self._event(key,s,"cooldown_elapsed",now)
        if s.phase=="half_open" and s.probe_until and now>=s.probe_until:
            s.probe_until=0
            s.generation+=1
            self._event(key,s,"probe_lease_expired",now)

    def start(self,key):
        now=self.clock()
        with self.lock:
            s=self._get(key,now)
            if s is None:
                return None
            self._advance(key,s,now)
            allowed=s.phase=="closed" or s.phase=="half_open" and not s.probe_until
            probe=allowed and s.phase=="half_open"
            if probe:
                s.probe_until=now+PROBE_LEASE
                s.probes+=1
                self._event(key,s,"probe_admitted",now)
            if allowed:
                s.admitted+=1
            else:
                s.would_block+=1
            self.version+=1
            return Ticket(key,s,s.generation,allowed,probe,now)

    def legacy_skip(self,key):
        with self.lock:
            s=self._get(key,self.clock())
            if s is not None:
                s.legacy_skips+=1
                self.version+=1

    def finish(self,ticket,kind,retry_hint=None,health_hint=False):
        if ticket is None:
            return
        now=self.clock()
        with self.lock:
            s=self.states.get(ticket.key)
            if s is None or s is not ticket.state:
                return
            s.touched=now
            self._advance(ticket.key,s,now)
            self.version+=1
            if not ticket.allowed or ticket.generation!=s.generation:
                s.ignored_outcomes+=1
                return
            if ticket.probe:
                s.probe_until=0
                # A cancelled/ambiguous probe doesn't prove recovery or failure.
                if kind not in POLICY and kind!="success":
                    s.generation+=1
                    self._event(ticket.key,s,"probe_inconclusive",now)
                    return
            if kind=="success":
                if s.phase=="half_open":
                    s.phase="closed"
                    s.generation+=1
                    s.until=0
                    s.reason=""
                    self._event(ticket.key,s,"probe_succeeded",now)
                s.streak=0
                return
            if kind not in POLICY:
                return
            base,cap=POLICY[kind]
            # One generation change per opening; older concurrent results
            # cannot clear or extend it. Count consecutive admitted failures.
            s.streak=min(s.streak+1,32)
            delay=min(cap,base*2**min(s.streak-1,16))
            if health_hint and kind in ("failed","timeout","rate_limited"):
                delay=min(cap,delay*2)
            if kind=="rate_limited":
                hint=retry_after(retry_hint,now)
                if hint is not None:
                    delay=max(delay,hint)
            s.phase="open"
            s.generation+=1
            s.until=now+delay
            s.probe_until=0
            s.reason=kind
            self._event(ticket.key,s,"health_extended" if health_hint and kind in ("failed","timeout","rate_limited") else kind,now)

    def snapshot(self):
        now=self.clock()
        with self.lock:
            for k,s in self.states.items():
                self._advance(k,s,now)
            return self.version,[(k,asdict(s)) for k,s in self.states.items()],list(self.events),self.dropped

    def restore(self,rows,events,dropped):
        now=self.clock()
        with self.lock:
            self.states={}
            for key,data in rows[:MAX_KEYS]:
                if not isinstance(data,dict) or data.get("phase") not in ("closed","open","half_open"):
                    continue
                try:
                    s=State(**data)
                    if now-s.touched>RETENTION and s.until<=now:
                        continue
                    # A process restart cannot retain an in-flight probe.
                    s.probe_until=0
                    s.generation+=1
                    self.states[tuple(key)]=s
                except (TypeError,ValueError):
                    continue
            self.events=deque(events[-MAX_EVENTS:],maxlen=MAX_EVENTS)
            self.dropped=dropped
            self.version+=1


def health_hint(provider,model):
    """Use only the exact current model, a complete fresh snapshot, and
    recent failure evidence. Never open a circuit on historical score alone."""
    service=health._service
    if service is None or service.snapshot is None or service.refresh_failed:
        return False
    snap=service.snapshot
    if service.path!=str(service.core.DB_PATH) or time.time()-snap["generated_at"]>health.STALE_SECONDS:
        return False
    if snap["coverage"].get("cloud_truncated"):
        return False
    if health.label(provider)!=provider or health.label(model)!=model:
        return False
    def find(hours):
        for p in snap["windows"][hours]:
            if p["type"]=="provider" and p["id"]==provider and p["configured"]:
                return next((m for m in p["models"] if m["model"]==model and m["configured"]),None)
        return None
    long,short=find(24),find(1)
    if not long or not short or long["score"] is None or long["stale"]:
        return False
    recent=sum(short["counts"].get(k,0) for k in ("failed","rate_limited"))
    return long["score"]<60 and long["effective_attempts"]>=20 and recent>=3


def _db(path):
    return sqlite3.connect(str(path),timeout=1)


def load(path):
    with closing(_db(path)) as db,db:
        db.execute("""CREATE TABLE IF NOT EXISTS CircuitShadowSnapshot(
                   id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL, updated_at REAL NOT NULL)""")
        row=db.execute("SELECT payload FROM CircuitShadowSnapshot WHERE id=1").fetchone()
        if row:
            data=json.loads(row[0])
            return data["rows"],data["events"],data.get("dropped",0)
        return [],[],0


def save(path,rows,events,dropped):
    with closing(_db(path)) as db,db:
        db.execute("""CREATE TABLE IF NOT EXISTS CircuitShadowSnapshot(
                   id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL, updated_at REAL NOT NULL)""")
        db.execute("""INSERT INTO CircuitShadowSnapshot(id,payload,updated_at) VALUES(1,?,?)
            ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at""",
                   (json.dumps({"rows":rows,"events":events,"dropped":dropped},allow_nan=False),time.time()))


class Service:
    def __init__(self,core):
        self.core=core
        # Active is intentionally not accepted in this release.
        self.mode="disabled" if os.getenv("AIPROXY_CIRCUIT_BREAKER_MODE","shadow").lower()=="disabled" else "shadow"
        self.engine=Engine()
        self.path=None
        self.task=None
        self.stop_event=None
        self.ready=False
        self.persist_error=False
        self.persisted=-1
        self.persisted_at=None
        self.observer_errors=0

    async def start(self):
        if self.mode=="disabled":
            return
        if self.ready:
            return
        self.ready=False
        self.path=str(self.core.DB_PATH)
        self.engine=Engine()
        self.persisted=-1
        self.persisted_at=None
        self.persist_error=False
        self.observer_errors=0
        try:
            data=await asyncio.to_thread(load,self.path)
            self.engine.restore(*data)
        except Exception:
            self.persist_error=True
            log.warning("Circuit shadow restore failed")
        self.ready=True
        self.stop_event=asyncio.Event()
        self.task=asyncio.create_task(self.loop())

    async def flush(self):
        version,rows,events,dropped=self.engine.snapshot()
        if version==self.persisted:
            return
        try:
            await asyncio.to_thread(save,self.path,rows,events,dropped)
            self.persisted=version
            self.persisted_at=time.time()
            self.persist_error=False
        except Exception:
            self.persist_error=True
            log.warning("Circuit shadow persistence failed")

    async def loop(self):
        while self.ready:
            try:
                await asyncio.wait_for(self.stop_event.wait(),10)
            except asyncio.TimeoutError:
                await self.flush()

    async def stop(self):
        self.ready=False
        if self.task:
            # Do not cancel to_thread: a late old write could overwrite the final snapshot.
            self.stop_event.set()
            await asyncio.gather(self.task,return_exceptions=True)
            self.task=None
        if self.path:
            await self.flush()

    def read(self,provider="",offset=0,limit=30):
        if not isinstance(provider,str) or len(provider)>160:
            raise ValueError("Invalid provider filter")
        if type(offset) is not int or not 0<=offset<=10000 or type(limit) is not int or not 1<=limit<=100:
            raise ValueError("Invalid pagination")
        _,rows,events,dropped=self.engine.snapshot()
        now=time.time()
        rows=[(k,v) for k,v in rows if not provider or health.label(k[0])==provider]
        rows.sort(key=lambda item:(item[1]["phase"]=="closed",-item[1]["touched"],item[0]))
        counts={k:sum(v["phase"]==k for _,v in rows) for k in ("closed","open","half_open")}
        selected=[{"provider":health.label(k[0]),"model":health.label(k[1]),**v,
                   "retry_seconds":max(0,round(v["until"]-now)) if v["phase"]=="open" else 0,
                   "probe_in_flight":bool(v["probe_until"]>now)} for k,v in rows[offset:offset+limit]]
        return {"mode":self.mode,"status":"ok" if self.ready else self.mode if self.mode=="disabled" else "warming_up",
                "enforcement":False,"counts":counts,"total":len(rows),
                "would_block":sum(v["would_block"] for _,v in rows),
                "legacy_skips":sum(v["legacy_skips"] for _,v in rows),
                "states":selected,"next_offset":offset+limit if offset+limit<len(rows) else None,
                "events":[{**e,"provider":health.label(e["provider"]),"model":health.label(e["model"])}
                          for e in reversed(events) if not provider or health.label(e["provider"])==provider][:30],
                "persist_error":self.persist_error,"persisted_at":self.persisted_at,
                "observer_errors":self.observer_errors,"capacity_drops":dropped,
                "notes":["Hypothetical decisions only; existing routing and Codex blocks unchanged.",
                         "Counters are cumulative for retained circuits, not request-level savings. Existing Codex registry exclusions occur before this observer.",
                         "Retry-After accepts seconds or HTTP dates; safety limit seven days. Snapshot flush every 10 seconds; abrupt restart may lose recent updates.",
                         "Would-block counts include only attempts reaching the new observer after existing gates.",
                         "Late and hypothetically denied results are ignored by the simulation.",
                         "Confirmed auth errors use a bounded advisory cooldown; existing reauth rules remain authoritative.",
                         "No active enforcement, worker changes, or extra provider requests."]}


_service=None


def _current():
    s=_service
    return s if s and s.ready and s.path==str(s.core.DB_PATH) else None


def _key(endpoint):
    if endpoint.get("api_mode")=="compute_worker":
        return None
    p,m=endpoint.get("name"),endpoint.get("model")
    return (p,m) if isinstance(p,str) and isinstance(m,str) and 0<len(p)<=160 and 0<len(m)<=160 else None


def observe_start(endpoint):
    s=_current()
    if s:
        try:
            key=_key(endpoint)
            if key:
                return s.engine.start(key)
        except Exception:
            s.observer_errors+=1
    return None


def observe_skip(endpoint):
    s=_current()
    if s:
        try:
            key=_key(endpoint)
            if key:
                s.engine.legacy_skip(key)
        except Exception:
            s.observer_errors+=1


def observe_finish(ticket,action,status,category,error,retry_hint):
    s=_current()
    if s and ticket is not None:
        try:
            kind=classify(action,status,category,error)
            s.engine.finish(ticket,kind,retry_hint,health_hint(*ticket.key) if kind in POLICY else False)
        except Exception:
            s.observer_errors+=1


def read(provider="",offset=0,limit=30):
    if _service is None:
        return {"mode":"shadow","status":"warming_up","enforcement":False,"states":[]}
    return _service.read(provider,offset,limit)


def install(core):
    global _service
    if _service is not None:
        return
    _service=Service(core)
    core.app.router.on_startup.append(_service.start)
    core.app.router.on_shutdown.append(_service.stop)

    @core.app.get("/admin/api/circuit-breaker",dependencies=[Depends(core.verify_admin)])
    async def circuit_breaker(provider:str=Query("",max_length=160),offset:int=Query(0,ge=0,le=10000),limit:int=Query(30,ge=1,le=100)):
        try:
            result=read(provider,offset,limit)
        except ValueError as exc:
            raise HTTPException(400,str(exc)) from exc
        return JSONResponse(result,headers={"Cache-Control":"no-store"})
