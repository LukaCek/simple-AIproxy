"""Shadow-only model selection and provider ranking.

No admission, routing, request mutation, inference probes or model substitution.
Only bounded derived metadata is retained; never store the request body.
"""
from __future__ import annotations

from collections import Counter, OrderedDict
import math
import os
import re
from threading import RLock
import time

from fastapi import Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

import circuit_breaker
import provider_health
import quota_manager
from compute_scheduler import predict_latency

PROFILES = {
    "balanced": (45, 25, 20, 10),
    "fastest": (25, 55, 10, 10),
    "reliable": (70, 10, 10, 10),
    "quota_saver": (25, 10, 55, 10),
    "local_first": (45, 25, 20, 10),
}
TIERS = {"easy": 1, "medium": 2, "hard": 3}
MAX_CANDIDATES = 64
MAX_DECISIONS = 200
MAX_TEXT = 8192
HARD = re.compile(r"\b(?:race condition|deadlock|architecture|arhitektur\w*|concurren\w*|sočasn\w*|security|varnost\w*|debug\w*|dokaz\w*|prove|refactor\w*|production|produkcij\w*|multi.step|integral\w*)\b", re.I)
CODE = re.compile(r"\b(?:python|javascript|typescript|sql|program\w*|funkcij\w*|function|implement\w*|kodo|code|račun\w*|calculate|analiz\w*|analy[sz]\w*)\b", re.I)
EASY = re.compile(r"^\s*(?:prevedi|translate|prepiši|transcribe|povzemi|summarize|popravi slovnico|fix grammar)\b", re.I)


def analyze(payload):
    """Conservative heuristic, not a calibrated probability or semantic judge."""
    messages = payload.get("messages")
    messages = messages if isinstance(messages, list) else []
    latest = ""
    chars = 0
    truncated = len(messages) > 64
    vision = False
    tools = bool(payload.get("tools") or payload.get("functions") or payload.get("tool_choice") not in (None, "none"))
    structured = bool(payload.get("response_format"))
    for m in messages[-64:]:
        if not isinstance(m, dict):
            truncated = True
            continue
        if m.get("tool_calls") or m.get("role") == "tool":
            tools = True
        content = m.get("content")
        if isinstance(content, str):
            chars += len(content)
            if m.get("role") == "user":
                latest = content[:MAX_TEXT]
                truncated |= len(content) > MAX_TEXT
        elif isinstance(content, list):
            pieces = []
            truncated |= len(content) > 64
            for part in content[:64]:
                if not isinstance(part, dict):
                    truncated = True
                    continue
                if part.get("type") in ("image_url", "input_image"):
                    vision = True
                elif part.get("type") not in ("text", "input_text"):
                    truncated = True
                value = part.get("text")
                if isinstance(value, str):
                    chars += len(value)
                    pieces.append(value[:MAX_TEXT])
            if m.get("role") == "user":
                latest = " ".join(pieces)[:MAX_TEXT]
        elif content is not None:
            truncated = True
    # System instructions and earlier turns can materially change difficulty.
    # Do not down-classify long or multi-turn histories to easy.
    output = payload.get("max_completion_tokens", payload.get("max_tokens"))
    long_output = type(output) is int and output > 2048
    reasoning = payload.get("reasoning_effort") not in (None, "none", "low") or payload.get("think") is True
    if truncated or HARD.search(latest) or reasoning:
        tier, confidence, reason = "hard", "heuristic", "complex_or_incomplete_context"
    elif tools or vision or structured or CODE.search(latest) or chars > 4000 or long_output:
        tier, confidence, reason = "medium", "heuristic", "capability_or_workload"
    elif EASY.search(latest) and len(messages) == 1 and chars <= 1000:
        tier, confidence, reason = "easy", "heuristic", "short_transform"
    else:
        tier, confidence, reason = "hard", "uncertain", "abstain"
    return {"tier":tier,"confidence":confidence,"reason":reason,
            "tools":tools,"vision":vision,"structured":structured,
            "reasoning":reasoning,"context_chars":min(chars,10**8),
            "context_partial":truncated}


def numeric(v,lo=0,hi=100):
    return float(v) if type(v) in (float,int) and math.isfinite(v) and lo<=v<=hi else None


def key(endpoint):
    return (str(endpoint.get("node_id") if endpoint.get("api_mode")=="compute_worker" else endpoint.get("name") or ""),
            str(endpoint.get("model") or ""))


def safe_key(k):
    return all(x and len(x)<=160 and provider_health.label(x)==x for x in k)


def capability(config,k):
    """Operator-reviewed exact provider/model mappings; never guess from names."""
    by_provider=config.get("capabilities")
    by_provider=by_provider if isinstance(by_provider,dict) else {}
    p=by_provider.get(k[0])
    c=p.get(k[1]) if isinstance(p,dict) else None
    if not isinstance(c,dict) or not isinstance(c.get("tier"),str) or c.get("tier") not in TIERS:
        return None
    return {"tier":c["tier"], **{f:c.get(f) is True for f in ("tools","vision","structured","reasoning")}}


def policy(config,group):
    groups=config.get("groups")
    p=groups.get(group,{}) if isinstance(groups,dict) else {}
    p=p if isinstance(p,dict) else {}
    profile=p.get("profile","balanced")
    return (profile if isinstance(profile,str) and profile in PROFILES else "balanced",
            p.get("allow_model_selection") is True)


def fresh_snapshot(service,path,now,max_age):
    snap=getattr(service,"snapshot",None)
    if not isinstance(snap,dict) or getattr(service,"path",None)!=path:
        return None
    if getattr(service,"error",False) or getattr(service,"refresh_failed",False):
        return None
    age=now-snap.get("generated_at",0)
    return snap if 0<=age<=max_age else None


def signals(path,now):
    """Read immutable cached snapshots only; do not invoke refresh or providers."""
    hs=fresh_snapshot(provider_health._service,path,now,45)
    qs=fresh_snapshot(quota_manager._service,path,now,30)
    health={}
    quota={}
    codex={}
    circuits={}
    if hs:
        coverage=hs.get("coverage",{})
        for p in hs.get("windows",{}).get(24,[]):
            if not p.get("configured") or coverage.get("cloud_truncated" if p.get("type")=="provider" else "compute_truncated"):
                continue
            for m in p.get("models",[]):
                if m.get("configured") and not m.get("stale"):
                    health[(p["id"],m["model"])]=m
    if qs:
        quota={(r["provider"],r["model"]):r for r in qs.get("rows",[]) if r.get("configured")}
        for w in qs.get("codex",[]):
            if w.get("pool")=="main" and not w.get("stale") and (w.get("reset_at") is None or w["reset_at"]>now):
                rem=numeric(w.get("remaining_percent"))
                if rem is not None:
                    codex.setdefault(w["provider"],[]).append(rem)
    cb=circuit_breaker._service
    if cb and cb.ready and cb.path==path and not cb.persist_error and not cb.observer_errors:
        # Pure read of live state, not Engine.snapshot(), which advances states.
        with cb.engine.lock:
            for k,s in cb.engine.states.items():
                if s.phase=="open" and s.until>now:
                    circuits[k]="open"
                elif s.phase=="half_open" or s.phase=="open":
                    circuits[k]="half_open"
                else:
                    circuits[k]="closed"
    return health,quota,codex,circuits


def quota_score(row,codex,now):
    values=[]
    if codex:
        values.append((min(codex),1.0))
    if row:
        for w in row.get("windows",[]):
            if w.get("partial") or w.get("stale") or (w.get("reset_at") is not None and w["reset_at"]<=now):
                continue
            if w.get("source")=="reported" and now-w.get("observed_at",0)>60:
                continue
            limit=numeric(w.get("limit"),1,10**12)
            rem=numeric(w.get("remaining"),0,10**12)
            if limit is None or rem is None or rem>limit:
                continue
            weight={"reported":0.65,"calculated":0.35,"estimated":0.15}.get(w.get("source"),0)
            if weight:
                values.append((rem/limit*100,weight))
    # Missing or lower-confidence data is neutral, never assumed free.
    return min((50+(v-50)*w for v,w in values),default=50)


def bounded_envelope(payload):
    """Bound extra shadow work even for large tool schemas and nested content."""
    stack=[(payload,0)]
    budget=65536
    nodes=0
    while stack:
        item,depth=stack.pop()
        nodes+=1
        if nodes>2048 or depth>24:
            return False
        if isinstance(item,str):
            budget-=len(item)
            if budget<0:
                return False
        elif isinstance(item,dict):
            if len(item)>2048-nodes-len(stack):
                return False
            for k,v in item.items():
                if not isinstance(k,str):
                    return False
                budget-=len(k)
                stack.append((v,depth+1))
        elif isinstance(item,list):
            if len(item)>2048-nodes-len(stack):
                return False
            stack.extend((v,depth+1) for v in item)
        elif item is not None and type(item) not in (int,float,bool):
            return False
        if budget<0:
            return False
    return True


def cooldown_active(core,endpoint,free_scope):
    """Read legacy state without the lazy deletion performed by its getter."""
    k=core.provider_cooldown_key(endpoint)
    now=time.monotonic()
    with core.provider_cooldowns_lock:
        return (core.provider_cooldowns.get(k,0)>now or
                (free_scope and core.provider_cooldowns.get(f"{core.FREE_POOL_UNAVAILABLE_SCOPE}::{k}",0)>now))


def rank(core,group,endpoints,payload,config,now,preference=None):
    analysis=analyze(payload)
    profile,allow_models=policy(config,group)
    if preference is not None:
        profile=preference.profile
    with core.config_lock:
        groups=core.config_data.get("groups",{})
        allow_models=allow_models and isinstance(groups,dict) and group in groups and group not in ("codex","local/auto")
    h,q,c,cb=signals(str(core.DB_PATH),now)
    rows=[]
    fallback=core.free_pool_can_fallback_bad_request(group,payload,len(endpoints))
    # Existing resolution is authoritative. Never expand nested groups or the
    # configured candidate set. Preserve local/auto and model aliases by default.
    # Oversized/unsupported envelopes are advisory abstentions, not a second
    # expensive full-payload serialization for each candidate.
    bounded_preflight=not analysis["context_partial"] and not analysis["vision"] and bounded_envelope(payload)
    for index,e in enumerate(endpoints[:MAX_CANDIDATES]):
        k=key(e)
        if not safe_key(k):
            continue
        worker=e.get("api_mode")=="compute_worker"
        reason=None
        if worker and not e.get("allow_private") and payload.get("aiproxy_visibility")!="public":
            reason="privacy"
        elif e.get("oauth_reauth_required"):
            reason="reauth"
        elif cooldown_active(core,e,fallback):
            reason="legacy_cooldown"
        elif bounded_preflight and core.provider_preflight_skip_reason(core.prepare_provider_chat_payload(payload,e,str(e.get("model") or "")),e):
            reason="legacy_preflight"
        cap=capability(config,k)
        if cap is None:
            fit="unknown"
        elif TIERS[cap["tier"]]<TIERS[analysis["tier"]] or any(analysis[f] and not cap[f] for f in ("tools","vision","structured","reasoning")):
            fit="insufficient"
        else:
            fit="fit"
        if worker and e.get("compute_metrics",{}).get("busy") and (
                preference is None or preference.queue_wait==0):
            reason=reason or "worker_busy"
        health=h.get(k,{})
        raw=numeric(health.get("score"))
        effective=numeric(health.get("effective_attempts"),0,10**8)
        reliability=50+(raw-50)*min(1,effective/50) if raw is not None and effective is not None else 50
        quota=quota_score(q.get(k),c.get(k[0]) if e.get("api_mode")=="codex_responses" else None,now)
        # Cloud timings are not workload-matched yet. Do not equate synthetic
        # first response with TTFT, or compare cloud and worker metrics.
        speed=50
        priority=100*(1-index/max(1,len(endpoints)-1))
        score=sum(w*v for w,v in zip(PROFILES[profile],(reliability,speed,quota,priority)))/100
        circuit=cb.get(k,"unknown")
        if circuit=="open":
            score-=10
        rows.append({"provider":provider_health.label(str(e.get("name") or "")),
                     "identity":provider_health.label(k[0]),"model":provider_health.label(k[1]),
                     "position":index,"eligible":reason is None,"reason":reason,
                     "capability":fit,"capability_tier":cap["tier"] if cap else None,"local":worker,"score":round(max(0,min(100,score)),2),
                     "health":round(reliability,2),"quota":round(quota,2),
                     "speed":speed,"priority":round(priority,2),"circuit_shadow":circuit})
    eligible=[r for r in rows if r["eligible"]]
    baseline=eligible[0] if eligible else None
    pool=eligible
    if baseline and not allow_models:
        pool=[r for r in eligible if r["model"]==baseline["model"]]
    if allow_models:
        # Unknown capabilities are not permission to change model classes.
        fit=[r for r in pool if r["capability"]=="fit"]
        if fit and analysis["confidence"]!="uncertain":
            pool=fit
            # Economy profiles prefer the lowest reviewed tier that meets the
            # requirements, not a model whose capability is merely unknown.
            if profile=="quota_saver":
                minimum=min(TIERS[r["capability_tier"]] for r in pool)
                pool=[r for r in pool if TIERS[r["capability_tier"]]==minimum]
        elif baseline:
            pool=[r for r in pool if r["model"]==baseline["model"]]
    if analysis["tools"] or analysis["vision"] or analysis["structured"] or analysis["reasoning"]:
        # For explicit feature requirements a missing capability record is
        # not positive evidence; do not make a speculative recommendation.
        pool=[r for r in pool if r["capability"]=="fit"]
    if group=="local/auto" and baseline:
        pool=[r for r in pool if r["model"]==baseline["model"]]
    pool=[r for r in pool if r["capability"]!="insufficient"]
    if pool and all(r["local"] for r in pool) and len({r["model"] for r in pool})==1:
        for r in pool:
            latency=predict_latency(endpoints[r["position"]],payload)
            speed=100/(1+max(0,latency)/10)
            r["score"]=round(max(0,min(100,r["score"]+PROFILES[profile][1]*(speed-50)/100)),2)
            r["speed"]=round(speed,2)
    if profile=="local_first" or (preference is not None and preference.provider_selection=="prefer_workers"):
        pool=sorted(pool,key=lambda r:(not r["local"],-r["score"],r["position"]))
    elif preference is not None and preference.profile=="fastest" and preference.provider_selection=="any":
        pool=sorted(pool,key=lambda r:(r["local"],-r["score"],r["position"]))
    else:
        pool=sorted(pool,key=lambda r:(-r["score"],r["position"]))
    suggested=pool[0] if pool else None
    # No recommendation from a truncated candidate universe.
    if len(endpoints)>MAX_CANDIDATES or len(rows)!=len(endpoints) or not bounded_preflight:
        suggested=None
    def brief(r):
        return {k:r[k] for k in ("provider","model","identity","position")} if r else None
    return {"group":provider_health.label(group),"profile":profile,"model_selection_opt_in":allow_models,
            "routing_preferences":preference.public() if preference is not None else None,
            "analysis":analysis,"baseline":brief(baseline),"suggested":brief(suggested),
            "candidates":rows[:24],"candidate_count":len(endpoints),
            "truncated":len(rows)>24 or len(rows)!=len(endpoints),
            "actual_first_recorded":None,"actual_last_recorded":None,"at":now}


class Observer:
    def __init__(self,core):
        self.core=core
        self.lock=RLock()
        self.recent=OrderedDict()
        self.counts=Counter()
        self.disabled=os.getenv("AIPROXY_ADAPTIVE_ROUTING_MODE","shadow").lower()=="disabled"

    def observe(self,group,endpoints,payload,request_id,preference=None):
        if self.disabled:
            return
        try:
            with self.core.config_lock:
                config=self.core.config_data.get("adaptive_routing",{})
                config=config if isinstance(config,dict) else {}
            decision=rank(self.core,group,endpoints,payload,config,time.time(),preference=preference)
            with self.lock:
                self.recent[request_id]=decision
                self.counts["decisions"]+=1
                self.counts["abstained"]+=decision["suggested"] is None
                self.counts["different_suggestion"]+=bool(decision["suggested"] and decision["suggested"]!=decision["baseline"])
                self.counts["unknown_complexity"]+=decision["analysis"]["confidence"]=="uncertain"
                while len(self.recent)>MAX_DECISIONS:
                    self.recent.popitem(last=False)
        except Exception:
            with self.lock:
                self.counts["observer_errors"]+=1

    def outcome(self,request_id,provider,model,action,status,category):
        if self.disabled:
            return
        try:
            kind=provider_health.classify_attempt(action,status,category)
            if kind=="skipped":
                return
            item={"provider":provider_health.label(provider),"model":provider_health.label(model),"outcome":kind}
            with self.lock:
                d=self.recent.get(request_id)
                if d is not None:
                    if d["actual_first_recorded"] is None:
                        d["actual_first_recorded"]=item
                    d["actual_last_recorded"]=item
        except Exception:
            with self.lock:
                self.counts["observer_errors"]+=1

    def status(self):
        with self.lock:
            return {"mode":"disabled" if self.disabled else "shadow","enforcement":False,
                    "classifier":"heuristic_v1","status":"ok","retained":len(self.recent),
                    **{k:self.counts[k] for k in ("decisions","abstained","different_suggestion","unknown_complexity","observer_errors")}}

    def read(self,group="",limit=10):
        if not isinstance(group,str) or len(group)>160 or type(limit) is not int or not 1<=limit<=10:
            raise ValueError("Invalid group or limit")
        with self.lock:
            rows=[dict(v) for v in reversed(self.recent.values()) if not group or v["group"]==group][:limit]
            return {**self.status(),"recent":rows,"profiles":PROFILES,
                    "notes":["Recommendations only; no request is redirected or repeated.",
                             "Complexity is heuristic, not a calibrated quality prediction.",
                             "Model changes require explicit per-group opt-in and operator-reviewed capabilities; unknown capability never proves fit.",
                             "Cloud speed is neutral until workload-comparable timings exist.",
                             "Large/unsupported envelopes or unknown required capabilities may abstain; existing preflight remains authoritative.",
                             "Quota estimates are not account balances; circuit state is advisory.",
                             "Actual outcomes are recorded attempts, not proof of semantic correctness.",
                             "In-memory history is bounded and resets on process restart."]}


_service=None


def observe(group,endpoints,payload,request_id,preference=None):
    if _service is not None:
        _service.observe(group,endpoints,payload,request_id,preference=preference)


def outcome(request_id,provider,model,action,status,category):
    if _service is not None:
        _service.outcome(request_id,provider,model,action,status,category)


def status():
    return _service.status() if _service else {"mode":"shadow","enforcement":False,"status":"warming_up"}


def read(group="",limit=10):
    return _service.read(group,limit) if _service else {**status(),"recent":[]}


def install(core):
    global _service
    if _service is not None:
        return
    _service=Observer(core)

    @core.app.get("/admin/api/adaptive-routing",dependencies=[Depends(core.verify_admin)])
    async def api(group:str=Query("",max_length=160),limit:int=Query(10,ge=1,le=10)):
        try:
            return JSONResponse(read(group,limit),headers={"Cache-Control":"no-store"})
        except ValueError as exc:
            raise HTTPException(400,str(exc)) from exc

    @core.app.get("/admin/adaptive-routing",response_class=HTMLResponse,dependencies=[Depends(core.verify_admin)])
    def page(request:Request):
        return core.templates.TemplateResponse(request=request,name="adaptive_routing.html",context={})
