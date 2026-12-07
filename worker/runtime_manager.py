"""Bounded model residency within one worker. No parallel inference.

All mutations are serialized by the existing Worker.lock. The proxy never
controls ports, launches processes or grants additional CPU/RAM capacity.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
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
            old.last_used=time.monotonic()
            old.hits+=1
            self.hits+=1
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
        # Compute a conservative lower-bound plan before eviction; if host
        # pressure changes, recheck after each stop instead of oversubscribing.
        while not self._fits(required,exclusive):
            candidates=[r for r in self.entries.values() if r.model not in protected]
            if not candidates:
                raise RuntimeError("Insufficient RAM for requested runtime")
            victim=min(candidates,key=lambda r:r.last_used)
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
            return runtime
        except BaseException:
            await finish_cleanup(self._stop(runtime))
            raise

    async def close(self):
        for mid in list(self.entries):
            await self.unload(mid)
