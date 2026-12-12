"""Bounded model residency within one worker. No parallel inference.

All mutations are serialized by the existing Worker.lock. The proxy never
controls ports, launches processes or grants additional CPU/RAM capacity.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import math
import time

MAX_RUNTIMES = 4


def parse_limit(value):
    if value == "auto":
        return MAX_RUNTIMES
    if isinstance(value, str) and value in ("1", "2", "3", "4"):
        return int(value)
    if type(value) is int and 1 <= value <= MAX_RUNTIMES:
        return value
    raise ValueError("WORKER_MAX_LOADED_MODELS must be 1..4 or auto")


@dataclass
class Runtime:
    model: str
    port: int
    fingerprint: tuple
    file_bytes: int
    reserved_bytes: int
    process: object = None
    stderr_task: asyncio.Task | None = None
    ready: bool = False
    last_used: float = 0
    load_seconds: float = 0
    hits: int = 0
    exclusive: bool = False
    demand_score: float = 0.
    demand_at: float = 0.

    @property
    def alive(self):
        return self.process is not None and self.process.returncode is None


async def finish_cleanup(coro):
    """Do not abandon a child process on ordinary task cancellation."""
    task = asyncio.create_task(coro)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


class RuntimeManager:
    def __init__(self, maximum, base_port, memory_limit, memory_available,
                 memory_used, safety_margin):
        self.maximum = parse_limit(maximum)
        self.base_port = base_port
        self.memory_limit = memory_limit
        self.memory_available = memory_available
        self.memory_used = memory_used
        self.safety_margin = safety_margin
        self.entries: dict[str, Runtime] = {}
        self.loads = self.hits = self.evictions = 0
        self.load_estimates={}
        self.demand_history={}

    def get(self, mid, fingerprint=None):
        r = self.entries.get(mid)
        if r and r.ready and r.alive and (fingerprint is None or r.fingerprint == fingerprint):
            return r
        return None

    def loaded(self):
        return [r for r in self.entries.values() if r.ready and r.alive]

    def snapshot(self):
        return [{"model":r.model,"ready":True,"reserved_bytes":r.reserved_bytes,
                 "load_seconds":round(r.load_seconds,3),"hits":r.hits}
                for r in self.loaded()]

    def _port(self):
        occupied = {r.port for r in self.entries.values()}
        return next(p for p in range(self.base_port,self.base_port+self.maximum)
                    if p not in occupied)

    def _margin(self):
        # Additional shared headroom for several CPU processes.
        return max(self.safety_margin(), self.memory_limit() // 10)

    def _fits(self, required, exclusive):
        entries = list(self.entries.values())
        if len(entries) >= self.maximum or (entries and exclusive) or any(r.exclusive for r in entries):
            return False
        # The existing single-model estimator counts clean file cache as
        # reclaimable. Loaded GGUFs must not be treated as free RAM here.
        # Charge their whole file size back, plus a separate reservation ledger.
        # Unknown cgroup measurements permit only an isolated runtime.
        if entries and self.memory_used() is None:
            return False
        available = self.memory_available() - sum(r.file_bytes for r in entries)
        ledger = self.memory_limit() - sum(r.reserved_bytes for r in entries)
        return required + self._margin() <= min(available, ledger)

    @staticmethod
    def _retention(runtime, now):
        """Cost of evicting a live model, in relative units.

        Recent repeated use and measured cold startup are valuable. Decay
        old popularity so stale runtimes cannot monopolize memory forever.
        Divide by reserved RAM to favor freeing expensive-to-keep models.
        """
        age=max(0.,now-runtime.last_used)
        recent=math.exp(-min(age,3600.)/120.)
        cost=max(1.,min(runtime.load_seconds,120.))
        demand=(runtime.demand_score*math.exp(-max(0.,now-runtime.demand_at)/300.)
                if runtime.demand_at else runtime.hits)
        return (recent*(1+math.log1p(min(demand,1000)))*cost /
                max(0.25,runtime.reserved_bytes/1024**3),runtime.last_used,runtime.model)

    def record_use(self,runtime,*,hit=True):
        now=time.monotonic()
        previous,at=self.demand_history.pop(runtime.model,(0.,now))
        score=min(1000.,previous*math.exp(-max(0.,now-at)/300.)+1.)
        self.demand_history[runtime.model]=(score,now)
        while len(self.demand_history)>128:
            self.demand_history.pop(next(iter(self.demand_history)))
        runtime.demand_score,runtime.demand_at=score,now
        runtime.last_used=now
        if hit:
            runtime.hits+=1
            self.hits+=1

    def admission_plan(self, mid, fingerprint, required, exclusive, protected=(),
                       *, available=None, limit=None, used="sample"):
        """Non-mutating advisory: can fit now, needs evictions, or blocked.

        Post-eviction memory is an optimistic upper estimate, not guaranteed
        reclaim. load() still checks actual available RAM and ledger after
        every eviction and after startup. Never advertise a protected victim.
        """
        if self.get(mid,fingerprint) is not None:
            return {"state":"warm","evictions":0,"eviction_cost_ms":0,"required_bytes":required}
        limit=self.memory_limit() if limit is None else limit
        available=self.memory_available() if available is None else available
        used=self.memory_used() if used=="sample" else used
        margin=max(self.safety_margin(),limit//10)
        entries=[r for r in self.entries.values() if r.alive]
        freed=0
        victims=[]
        now=time.monotonic()
        def fits():
            if (len(entries)>=self.maximum or (entries and exclusive)
                    or any(r.exclusive for r in entries) or (entries and used is None)
                    or any(r.model==mid for r in entries)):
                return False
            physical=min(limit,available+freed)-sum(r.file_bytes for r in entries)
            ledger=limit-sum(r.reserved_bytes for r in entries)
            return required+margin<=min(physical,ledger)
        def result(state):
            measured=self.load_estimates.get(mid)
            return {"state":state,"evictions":len(victims),
                    "eviction_cost_ms":round(sum(min(3600.,max(0.,r.load_seconds)) for r in victims)*1000),
                    "required_bytes":required,
                    **({"load_estimate_ms":round(measured*1000)} if measured is not None else {})}
        if required+margin>limit:
            return result("blocked")
        while not fits():
            candidates=[r for r in entries if r.model not in protected]
            if not candidates:
                return result("blocked")
            # A stale fingerprint must be replaced, irrespective of popularity.
            victim=min(candidates,key=lambda r:(r.model!=mid,self._retention(r,now)))
            entries.remove(victim)
            victims.append(victim)
            freed+=victim.reserved_bytes
        return result("evict" if victims else "cold")

    async def _stop(self, runtime):
        # Keep the entry/port reserved until the child has really stopped.
        runtime.ready = False
        proc = runtime.process
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(),15)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await asyncio.wait_for(proc.wait(),15)
        if runtime.stderr_task is not None:
            runtime.stderr_task.cancel()
            await asyncio.gather(runtime.stderr_task,return_exceptions=True)
        if self.entries.get(runtime.model) is runtime:
            self.entries.pop(runtime.model)

    async def unload(self, mid):
        runtime = self.entries.get(mid)
        if runtime is not None:
            await finish_cleanup(self._stop(runtime))

    async def prune(self, allowed, fingerprints):
        for mid,r in list(self.entries.items()):
            if mid not in allowed or fingerprints.get(mid)!=r.fingerprint or not r.alive:
                await self.unload(mid)

    async def load(self, mid, fingerprint, file_bytes, required, exclusive, spawn,
                   health, capture, protected=(), *, evict=True):
        """Reserve and launch only after a conservative admission decision."""
        for name,r in list(self.entries.items()):
            if not r.alive:
                await self.unload(name)
        old=self.get(mid,fingerprint)
        if old is not None:
            self.record_use(old)
            return old
        # Fail impossible requests before destroying working runtimes.
        if required+self._margin()>self.memory_limit():
            raise RuntimeError("Model exceeds multi-runtime RAM limit")
        if required+self._margin()>self.memory_available()+sum(
                r.reserved_bytes for r in self.entries.values() if r.model not in protected):
            raise RuntimeError("Insufficient RAM for requested runtime")
        if not evict and (mid in self.entries or not self._fits(required, exclusive)):
            raise RuntimeError("Smart preload would displace a resident model or exceed RAM")
        if mid in self.entries:
            if mid in protected:
                raise RuntimeError("Runtime is reserved")
            await self.unload(mid)
        # Do not destroy healthy residents if even optimistic reclamation
        # cannot fit the target. Actual checks below remain authoritative.
        plan=self.admission_plan(mid,fingerprint,required,exclusive,protected)
        if plan["state"]=="blocked":
            raise RuntimeError("Insufficient RAM for requested runtime")
        # If host pressure changes, recheck after each stop, never oversubscribe.
        while not self._fits(required,exclusive):
            candidates=[r for r in self.entries.values() if r.model not in protected]
            if not candidates:
                raise RuntimeError("Insufficient RAM for requested runtime")
            victim=min(candidates,key=lambda r:self._retention(r,time.monotonic()))
            await self.unload(victim.model)
            self.evictions+=1
        runtime=Runtime(mid,self._port(),fingerprint,file_bytes,required,exclusive=exclusive)
        self.entries[mid]=runtime
        started=time.monotonic()
        try:
            # Spawn is shielded so cancellation cannot lose a new process handle.
            spawning=asyncio.create_task(spawn(runtime.port))
            try:
                runtime.process=await asyncio.shield(spawning)
            except asyncio.CancelledError:
                runtime.process=await spawning
                raise
            runtime.stderr_task=asyncio.create_task(capture(runtime.process,mid))
            await health(runtime)
            if not runtime.alive:
                raise RuntimeError("llama-server crashed during startup")
            # Refuse to advertise readiness if startup already consumed the
            # safety buffer. Actual residency remains subject to kernel limits.
            if self.memory_available()-sum(r.file_bytes for r in self.entries.values())<self._margin():
                raise RuntimeError("Runtime startup consumed RAM safety margin")
            runtime.ready=True
            runtime.last_used=time.monotonic()
            runtime.load_seconds=runtime.last_used-started
            self.loads+=1
            self.record_use(runtime,hit=False)
            previous=self.load_estimates.pop(mid,None)
            measured=min(3600.,max(0.,runtime.load_seconds))
            self.load_estimates[mid]=measured if previous is None else .7*measured+.3*previous
            while len(self.load_estimates)>128:
                self.load_estimates.pop(next(iter(self.load_estimates)))
            return runtime
        except BaseException:
            await finish_cleanup(self._stop(runtime))
            raise

    async def close(self):
        for mid in list(self.entries):
            await self.unload(mid)
