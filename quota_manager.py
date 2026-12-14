"""Passive quota accounting. Never mutates an upstream request or gates routing."""
from __future__ import annotations

import asyncio
from collections import defaultdict, deque
from contextlib import closing
from dataclasses import dataclass, field
import json
import logging
import math
import re
import sqlite3
from threading import RLock
import time
from urllib.parse import urlsplit
import uuid

from fastapi import Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

import circuit_breaker
import provider_health

MAX_ROWS = 20000
MAX_ACTIVE = 4096
MAX_KEYS = 4096
MAX_EVENT = 256 * 1024
MAX_BODY = 2 * 1024 * 1024
LEASE = 3600
DAY = 86400
REFRESH = 10
LIMIT_KEYS = ("rpm", "rpd", "tpm", "tpd", "neurons_per_day_shared")
log = logging.getLogger(__name__)


def number(value, maximum=10**12):
    if type(value) is int and 0 <= value <= maximum:
        return value
    return None


def finite(value, maximum=10**12):
    if type(value) in (int, float) and 0 <= value <= maximum and math.isfinite(value):
        return float(value)
    return None


def limits(metadata):
    raw = metadata.get("free_limits") if isinstance(metadata, dict) else None
    if not isinstance(raw, dict):
        return {}
    return {k:v for k in LIMIT_KEYS if (v:=number(raw.get(k))) is not None and v>0}


def usage_of(value):
    """Only numeric top-level usage or terminal Responses/Groq usage.
    Never interpret arbitrary tool arguments, content or deltas as usage."""
    if not isinstance(value, dict):
        return None
    raw = value.get("usage")
    if value.get("type") in ("response.completed","response.incomplete","response.failed"):
        response = value.get("response")
        raw = response.get("usage") if isinstance(response,dict) else None
    elif not isinstance(raw,dict) and isinstance(value.get("x_groq"),dict):
        raw = value["x_groq"].get("usage")
    if not isinstance(raw, dict):
        return None
    inp = number(raw.get("input_tokens",raw.get("prompt_tokens")))
    out = number(raw.get("output_tokens",raw.get("completion_tokens")))
    total = number(raw.get("total_tokens"))
    if total is None and inp is not None and out is not None:
        total = inp+out
    if total is None or total>10**12 or (inp is not None and out is not None and inp+out!=total):
        return None
    usage = {"input_tokens":inp,"output_tokens":out,"total_tokens":total}
    input_details = raw.get("input_tokens_details", raw.get("prompt_tokens_details"))
    if isinstance(input_details, dict):
        cached = number(input_details.get("cached_tokens"))
        if cached is not None and (inp is None or cached <= inp):
            usage["cached_input_tokens"] = cached
    details = raw.get("output_tokens_details", raw.get("completion_tokens_details"))
    if isinstance(details, dict):
        reasoning_tokens = number(details.get("reasoning_tokens"))
        if reasoning_tokens is not None and (out is None or reasoning_tokens <= out):
            usage["reasoning_tokens"] = reasoning_tokens
    return usage


class UsageReader:
    """Bounded SSE event parser. Stores numeric metadata, not transcript history."""
    def __init__(self):
        self.buffer = b""
        self.data = []
        self.size = 0
        self.skip = False
        self.skip_line = False
        self.usage = None
        self.conflict = False

    def _value(self, raw):
        try:
            u=usage_of(json.loads(raw))
        except (ValueError,TypeError,RecursionError,UnicodeError):
            return
        if u is not None:
            if self.usage is not None and self.usage != u:
                self.conflict=True
            self.usage=u

    def _line(self,line):
        line=line.rstrip(b"\r")
        if not line:
            if not self.skip and self.data:
                self._value(b"\n".join(self.data))
            self.data=[]
            self.size=0
            self.skip=False
        elif not self.skip and line.startswith(b"data:"):
            part=line[5:].lstrip()
            self.size+=len(part)+1
            if self.size>MAX_EVENT:
                self.skip=True
                self.data=[]
            else:
                self.data.append(part)

    def feed(self,chunk):
        if not isinstance(chunk,bytes):
            return
        # Bound the parser's temporary split allocations as well as line size.
        if len(chunk)>65536:
            for start in range(0,len(chunk),65536):
                self.feed(chunk[start:start+65536])
            return
        # Avoid allocating an unbounded line when a provider sends large data.
        for i,part in enumerate(chunk.split(b"\n")):
            if i:
                if not self.skip_line:
                    self._line(self.buffer)
                self.buffer=b""
                self.skip_line=False
            if not self.skip_line:
                if len(self.buffer)+len(part)>MAX_EVENT:
                    self.buffer=b""
                    self.skip_line=True
                    self.skip=True
                    self.data=[]
                else:
                    self.buffer+=part

    def body(self,raw,content_type):
        if not isinstance(raw,bytes):
            return
        if "text/event-stream" in content_type.lower() or raw[:1024].lstrip()[:5]==b"data:":
            self.feed(raw)
        elif len(raw)<=MAX_BODY:
            self._value(raw)

    def finish(self):
        if not self.skip_line and self.buffer:
            self._line(self.buffer)
        self._line(b"")
        self.buffer=b""
        self.data=[]
        return None if self.conflict else self.usage


def duration(value):
    """Groq reset duration, e.g. 2m59.56s; no guessing epoch units."""
    if not isinstance(value,str) or len(value)>64:
        return None
    parts=re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?",value.strip())
    if not parts or not any(parts.groups()):
        return None
    h,m,s=parts.groups()
    n=int(h or 0)*3600+int(m or 0)*60+float(s or 0)
    return n if 0<n<=7*DAY else None


def header_int(headers,name):
    v=headers.get(name)
    if isinstance(v,str) and re.fullmatch(r"[0-9]{1,12}",v.strip()):
        return number(int(v))
    return None


def reported_headers(response,groq,now):
    h=response.headers
    result=[]
    if groq:
        # Official Groq docs: requests=RPD, tokens=TPM.
        for kind,suffix in (("rpd","requests"),("tpm","tokens")):
            rem=header_int(h,"x-ratelimit-remaining-"+suffix)
            lim=header_int(h,"x-ratelimit-limit-"+suffix)
            if rem is None or (lim is not None and (lim==0 or rem>lim)):
                continue
            reset=duration(h.get("x-ratelimit-reset-"+suffix))
            result.append({"unit":kind,"remaining":rem,"limit":lim,"reset_at":now+reset if reset else None,
                           "observed_at":now,"source":"reported","scope":"provider_header_scope_unknown"})
    retry=circuit_breaker.retry_after(h.get("retry-after"),now) if response.status_code==429 else None
    return result, now+retry if retry is not None else None


@dataclass
class Ticket:
    id: str
    key: tuple[str,str]
    started: float
    estimate: int | None
    limits: dict
    groq: bool
    would_exceed: bool
    reader: UsageReader = field(default_factory=UsageReader)
    headers: list = field(default_factory=list)
    retry_at: float | None = None
    content_type: str = ""
    body_seen: bool = False


class Ledger:
    def __init__(self,clock=time.time):
        self.clock=clock
        self.lock=RLock()
        self.rows=deque()
        self.by_key=defaultdict(deque)
        self.active={}
        self.headers={}
        self.retry={}
        self.dropped=0
        self.version=0
        self.coverage_since=clock()
        self.last_drop=0

    def _remove_first(self):
        row=self.rows.popleft()
        key=(row["provider"],row["model"])
        bucket=self.by_key[key]
        bucket.popleft()
        if not bucket:
            del self.by_key[key]

    def _append(self,row):
        key=(row["provider"],row["model"])
        self.rows.append(row)
        self.by_key[key].append(row)
        if len(self.rows)>MAX_ROWS:
            self._remove_first()
            self.dropped+=1
            self.last_drop=self.clock()
        self.version+=1

    def _finish_locked(self,t,action):
        self.active.pop(t.id,None)
        self._append({"id":t.id,"provider":t.key[0],"model":t.key[1],
                      "started":t.started,"finished":self.clock(),
                      "action":action,"estimate":t.estimate,"usage":t.reader.finish(),
                      "would_exceed":t.would_exceed})
        self.version+=1

    def prune(self,now):
        # Rows are in completion order; retain one day from completion.
        while self.rows and self.rows[0]["finished"]<now-DAY:
            self._remove_first()
            self.version+=1
        for t in list(self.active.values()):
            if now-t.started>=LEASE:
                self._finish_locked(t,"unknown")
        for key,items in list(self.headers.items()):
            if not items or now-max(x["observed_at"] for x in items.values())>DAY:
                self.headers.pop(key,None)
                self.version+=1
        for key,until in list(self.retry.items()):
            if until<=now:
                self.retry.pop(key,None)
                self.version+=1

    def window(self,key,seconds,now):
        return self._window(self.by_key.get(key,()),[t for t in self.active.values() if t.key==key],seconds,now)

    @staticmethod
    def _window(completed, pending, seconds, now):
        rows=[r for r in completed if r["started"]>=now-seconds]
        active=[t for t in pending if t.started>=now-seconds]
        reported=sum(r["usage"]["total_tokens"] for r in rows if r["usage"] is not None)
        unknown=[r for r in rows if r["usage"] is None]
        estimated=sum(r["estimate"] or 0 for r in unknown)
        reserved=sum(t.estimate or 0 for t in active)
        return {"attempts":len(rows),"active":len(active),"reported_tokens":reported,
                "estimated_tokens":estimated,"reserved_tokens":reserved,
                "missing_usage":len(unknown),"unbounded_estimates":sum(r["estimate"] is None for r in unknown)+sum(t.estimate is None for t in active),
                "would_exceed":sum(r["would_exceed"] for r in rows),
                "rate_limited":sum(r["action"]=="rate_limited" for r in rows)}

    def begin(self,key,estimate,lim,groq):
        now=self.clock()
        with self.lock:
            self.prune(now)
            if len(self.active)>=MAX_ACTIVE:
                self.dropped+=1
                self.last_drop=now
                self.version+=1
                return None
            # This is an advisory local rolling-window budget, not the
            # provider's actual account quota or admission decision.
            excess=False
            for sec,rk,tk in ((60,"rpm","tpm"),(DAY,"rpd","tpd")):
                if rk not in lim and tk not in lim:
                    continue
                w=self.window(key,sec,now)
                if rk in lim and w["attempts"]+w["active"]+1>lim[rk]:
                    excess=True
                if tk in lim and estimate is not None and w["reported_tokens"]+w["estimated_tokens"]+w["reserved_tokens"]+estimate>lim[tk]:
                    excess=True
            t=Ticket(uuid.uuid4().hex,key,now,estimate,lim,groq,excess)
            self.active[t.id]=t
            self.version+=1
            return t

    def response(self,t,response):
        with self.lock:
            if self.active.get(t.id) is not t:
                return
            now=self.clock()
            t.content_type=response.headers.get("content-type","")
            t.headers,t.retry_at=reported_headers(response,t.groq,now)
            if t.headers and (t.key in self.headers or len(self.headers)<MAX_KEYS):
                by_unit=self.headers.setdefault(t.key,{})
                for item in t.headers:
                    # Arrival order, not request-start order, is observation time.
                    by_unit[item["unit"]]=item
            if t.retry_at is not None and (t.key in self.retry or len(self.retry)<MAX_KEYS):
                self.retry[t.key]=max(t.retry_at,self.retry.get(t.key,0))
            self.version+=1

    def finish(self,t,action):
        with self.lock:
            if self.active.get(t.id) is t:
                self._finish_locked(t,action)

    def export(self):
        with self.lock:
            now=self.clock()
            self.prune(now)
            active=[{"id":t.id,"provider":t.key[0],"model":t.key[1],"started":t.started,
                     "finished":now,"action":"unknown","estimate":t.estimate,"usage":None,
                     "would_exceed":t.would_exceed} for t in self.active.values()]
            return self.version,{"rows":list(self.rows),"active":active,
                "headers":[[list(k),v] for k,v in self.headers.items()],
                "retry":[[list(k),v] for k,v in self.retry.items()],
                "coverage_since":self.coverage_since,"dropped":self.dropped,"last_drop":self.last_drop}

    def restore(self,data):
        with self.lock:
            self.coverage_since=data.get("coverage_since",self.clock())
            self.dropped=data.get("dropped",0)
            # A restart may omit observations between the last flush and crash.
            self.last_drop=max(data.get("last_drop",0),self.clock())
            for row in sorted(data.get("rows",[])+data.get("active",[]),key=lambda r:r["finished"])[-MAX_ROWS:]:
                self._append(row)
            self.headers={tuple(k):v for k,v in data.get("headers",[])[:MAX_KEYS]}
            self.retry={tuple(k):v for k,v in data.get("retry",[])[:MAX_KEYS]}
            self.prune(self.clock())

    def view(self,inventory):
        now=self.clock()
        with self.lock:
            self.prune(now)
            completed={k:list(v) for k,v in self.by_key.items()}
            pending=defaultdict(list)
            for t in self.active.values():
                pending[t.key].append(t)
            headers={k:dict(v) for k,v in self.headers.items()}
            retry=dict(self.retry)
            coverage_since,last_drop=self.coverage_since,self.last_drop
        keys=set(inventory)|set(completed)|set(pending)|set(headers)|set(retry)
        result=[]
        for key in sorted(keys):
            lim=inventory.get(key,{})
            minute=self._window(completed.get(key,()),pending.get(key,()),60,now)
            day=self._window(completed.get(key,()),pending.get(key,()),DAY,now)
            windows=[]
            for name,sec,w in (("rpm",60,minute),("rpd",DAY,day),("tpm",60,minute),("tpd",DAY,day)):
                if name not in lim:
                    continue
                tokens=name.startswith("t")
                used=w["reported_tokens"]+w["estimated_tokens"] if tokens else w["attempts"]
                reserved=w["reserved_tokens"] if tokens else w["active"]
                partial=now-coverage_since<sec or now-last_drop<sec or (tokens and w["unbounded_estimates"]>0)
                windows.append({"unit":name,"limit":lim[name],"used":used,"reserved":reserved,
                                "remaining":None if partial else max(0,lim[name]-used-reserved),
                                "source":"estimated" if tokens and (w["missing_usage"] or w["active"]) else "calculated",
                                "partial":partial,"scope":"local_endpoint_rolling","reset_at":None})
            if "neurons_per_day_shared" in lim:
                windows.append({"unit":"neurons_per_day_shared","limit":lim["neurons_per_day_shared"],
                                "remaining":None,"source":"unknown","scope":"shared_account_not_mapped"})
            for item in headers.get(key,{}).values():
                # Expired snapshots remain evidence, never refreshed synthetically.
                windows.append({**item,"stale":now-item["observed_at"]>60 or
                                (item["reset_at"] is not None and now>=item["reset_at"])})
            result.append({"provider":provider_health.label(key[0]),"model":provider_health.label(key[1]),
                           "configured":key in inventory,"windows":windows,
                           "minute":minute,"day":day,"retry_at":retry.get(key)})
        return result


def estimate(core,payload):
    # Explicit output cap required. No fabricated zero cost for unbounded calls.
    if not any((number(payload.get(k)) or 0)>0 for k in ("max_tokens","max_completion_tokens","max_output_tokens")):
        return None
    p=dict(payload)
    if "max_output_tokens" in p:
        p["max_completion_tokens"]=p.pop("max_output_tokens")
    return number(core.estimate_request_tokens(p))


def is_groq(endpoint):
    return urlsplit(str(endpoint.get("url") or "")).hostname=="api.groq.com"


def _db(path):
    return sqlite3.connect(str(path),timeout=1)


def load(path):
    with closing(_db(path)) as db,db:
        db.execute("""CREATE TABLE IF NOT EXISTS QuotaObserverSnapshot(
                   id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL, updated_at REAL NOT NULL)""")
        row=db.execute("SELECT payload FROM QuotaObserverSnapshot WHERE id=1").fetchone()
        return json.loads(row[0]) if row else None


def save(path,data):
    with closing(_db(path)) as db,db:
        db.execute("""CREATE TABLE IF NOT EXISTS QuotaObserverSnapshot(
                   id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL, updated_at REAL NOT NULL)""")
        db.execute("""INSERT INTO QuotaObserverSnapshot VALUES(1,?,?)
            ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at""",
                   (json.dumps(data,allow_nan=False),time.time()))


def codex_windows(path,names):
    now=time.time()
    result=[]
    with closing(_db(path)) as db:
        db.row_factory=sqlite3.Row
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='CodexQuota' AND type='table'").fetchone():
            return result
        for row in db.execute("SELECT provider,payload,checked_at,error FROM CodexQuota"):
            if row["provider"] not in names:
                continue
            try:
                data=json.loads(row["payload"])
                if not isinstance(data,dict):
                    continue
                groups=[("main",data.get("windows",[]))]
                for item in data.get("additional_rate_limits",[])[:20]:
                    if isinstance(item,dict):
                        groups.append((provider_health.label(item.get("name")),item.get("windows",[])))
                for group,windows in groups:
                    if not isinstance(windows,list):
                        continue
                    for w in windows[:10]:
                        if not isinstance(w,dict):
                            continue
                        rem=finite(w.get("remaining_percent"),100)
                        reset=finite(w.get("reset_at"))
                        checked=finite(row["checked_at"])
                        stale=bool(row["error"]) or checked is None or now-checked>360 or (reset is not None and reset<=now)
                        result.append({"provider":provider_health.label(row["provider"]),"pool":group,
                            "window":provider_health.label(w.get("kind")),"window_seconds":finite(w.get("window_seconds")),
                            "remaining_percent":rem,"reset_at":reset,"observed_at":checked,
                            "stale":stale,"source":"reported","scope":"codex_account_window"})
            except (TypeError,ValueError,KeyError):
                continue
    return result


class Service:
    def __init__(self,core):
        self.core=core
        self.ledger=Ledger()
        self.path=None
        self.task=None
        self.stop_event=None
        self.ready=False
        self.persisted=-1
        self.persisted_at=None
        self.error=False
        self.errors=0
        self.snapshot=None

    async def start(self):
        if self.ready:
            return
        self.path=str(self.core.DB_PATH)
        self.ledger=Ledger()
        self.persisted=-1
        self.persisted_at=None
        self.snapshot=None
        self.error=False
        self.errors=0
        try:
            data=await asyncio.to_thread(load,self.path)
            if data:
                self.ledger.restore(data)
        except Exception:
            self.error=True
            log.warning("Quota observer restore failed")
        self.ready=True
        self.stop_event=asyncio.Event()
        self.task=asyncio.create_task(self.loop())

    async def refresh(self):
        try:
            inventory={}
            codex=set()
            with self.core.config_lock:
                for p in self.core.config_data.get("providers",[]):
                    if not isinstance(p,dict) or not isinstance(p.get("name"),str):
                        continue
                    name=p["name"]
                    if p.get("api_mode")=="codex_responses":
                        codex.add(name)
                    metadata=p.get("model_metadata")
                    for model in p.get("models",[]) if isinstance(p.get("models"),list) else []:
                        if isinstance(model,str) and 0<len(name)<=160 and 0<len(model)<=160 and len(inventory)<MAX_KEYS:
                            inventory[(name,model)]=limits(metadata.get(model) if isinstance(metadata,dict) else None)
            version,data=self.ledger.export()
            if version!=self.persisted:
                await asyncio.to_thread(save,self.path,data)
                self.persisted=version
                self.persisted_at=time.time()
            rows=await asyncio.to_thread(self.ledger.view,inventory)
            cw=await asyncio.to_thread(codex_windows,self.path,codex)
            # Correlate with existing read-only analytics; never feed routing.
            cb=circuit_breaker._service
            states={}
            if cb and cb.ready and cb.path==self.path:
                _,items,_,_=cb.engine.snapshot()
                states={k:v["phase"] for k,v in items}
            hs=provider_health._service
            scores={}
            if hs and hs.snapshot and hs.path==self.path and not hs.refresh_failed and time.time()-hs.snapshot["generated_at"]<=provider_health.STALE_SECONDS:
                for p in hs.snapshot["windows"][24]:
                    if p["type"]=="provider":
                        for m in p["models"]:
                            scores[(p["id"],m["model"])]=m["score"] if not m["stale"] else None
            for row in rows:
                key=(row["provider"],row["model"])
                row["health_score"]=scores.get(key)
                row["circuit_shadow"]=states.get(key)
            self.snapshot={"generated_at":time.time(),"rows":rows,"codex":cw}
            self.error=False
        except Exception:
            self.error=True
            log.warning("Quota observer refresh failed")

    async def loop(self):
        while self.ready:
            await self.refresh()
            try:
                await asyncio.wait_for(self.stop_event.wait(),REFRESH)
            except asyncio.TimeoutError:
                pass

    async def stop(self):
        self.ready=False
        if self.task:
            self.stop_event.set()
            await asyncio.gather(self.task,return_exceptions=True)
            self.task=None
        if self.path:
            await self.refresh()

    def status(self):
        stale=self.error or bool(self.snapshot and time.time()-self.snapshot["generated_at"]>3*REFRESH)
        return {"mode":"observe_only","enforcement":False,
                "status":"stale" if stale else "ok" if self.snapshot else "warming_up",
                "observed_models":len(self.snapshot["rows"]) if self.snapshot else 0,
                "codex_windows":len(self.snapshot["codex"]) if self.snapshot else 0,
                "generated_at":self.snapshot["generated_at"] if self.snapshot else None,
                "persisted_at":self.persisted_at,"observer_errors":self.errors,
                "capacity_drops":self.ledger.dropped}

    def read(self,provider="",offset=0,limit=30):
        if not isinstance(provider,str) or len(provider)>160 or type(offset) is not int or not 0<=offset<=10000 or type(limit) is not int or not 1<=limit<=100:
            raise ValueError("Invalid filter or pagination")
        snap=self.snapshot or {"rows":[],"codex":[]}
        rows=[r for r in snap["rows"] if not provider or r["provider"]==provider]
        return {**self.status(),"coverage_since":self.ledger.coverage_since,
                "total":len(rows),"next_offset":offset+limit if offset+limit<len(rows) else None,
                "models":rows[offset:offset+limit],
                "codex":[r for r in snap["codex"] if not provider or r["provider"]==provider][:200],
                "notes":["Observe only; no routing, billing or provider-limit changes.",
                         "Local rolling minute/day estimates are not account balances. Multiple credentials may share a quota; do not sum them.",
                         "Requests counted at dispatch; usage missing or unbounded is not zero. Unknown output budget prevents complete token estimates.",
                         "Only chat provider dispatches observed after deployment; excludes workers, direct tests, audio and background jobs.",
                         "Reported Groq headers and cached Codex windows are separate from calculated local usage; stale values are not refreshed synthetically.",
                         "Cloudflare neurons are unknown unless measured by an appropriate provider source. No neuron or credit conversion guessed.",
                         "Snapshot persistence every 10 seconds; abrupt restart may lose recent observations. Active attempts restored as unknown; rolling coverage is partial after restart."]}


_service=None


def current():
    s=_service
    return s if s and s.ready and s.path==str(s.core.DB_PATH) else None


def observe_start(endpoint,payload):
    s=current()
    if s:
        try:
            if endpoint.get("api_mode")=="compute_worker":
                return None
            key=(endpoint.get("name"),endpoint.get("model"))
            if not all(isinstance(k,str) and 0<len(k)<=160 for k in key):
                return None
            return s.ledger.begin(key,estimate(s.core,payload),limits(endpoint.get("model_metadata")),is_groq(endpoint))
        except Exception:
            s.errors+=1
    return None


def observe_response(t,response):
    s=current()
    if s and t:
        try:
            s.ledger.response(t,response)
        except Exception:
            s.errors+=1


def observe_body(t,raw):
    s=current()
    if s and t:
        try:
            if not t.body_seen:
                t.body_seen=True
                t.reader.body(raw,t.content_type)
        except Exception:
            s.errors+=1


def observe_bytes(t,chunk):
    s=current()
    if s and t:
        try:
            if "text/event-stream" in t.content_type.lower() or t.content_type=="":
                t.reader.feed(chunk)
        except Exception:
            s.errors+=1


def observe_finish(t,action,status=None,category=None):
    s=current()
    if s and t:
        try:
            kind=provider_health.classify_attempt(action,status,category)
            s.ledger.finish(t,kind)
        except Exception:
            s.errors+=1


def status():
    return _service.status() if _service else {"mode":"observe_only","enforcement":False,"status":"warming_up"}


def read(provider="",offset=0,limit=30):
    return _service.read(provider,offset,limit) if _service else {**status(),"models":[],"codex":[]}


def install(core):
    global _service
    if _service is not None:
        return
    _service=Service(core)
    core.app.router.on_startup.append(_service.start)
    core.app.router.on_shutdown.append(_service.stop)

    @core.app.get("/admin/api/quotas",dependencies=[Depends(core.verify_admin)])
    async def quota_api(provider:str=Query("",max_length=160),offset:int=Query(0,ge=0,le=10000),limit:int=Query(30,ge=1,le=100)):
        try:
            return JSONResponse(read(provider,offset,limit),headers={"Cache-Control":"no-store"})
        except ValueError as exc:
            raise HTTPException(400,str(exc)) from exc

    @core.app.get("/admin/quotas",response_class=HTMLResponse,dependencies=[Depends(core.verify_admin)])
    def quota_page(request:Request):
        return core.templates.TemplateResponse(request=request,name="quotas.html",context={})
