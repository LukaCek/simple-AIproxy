"""Proxy slot reservation regression tests; no live worker or credentials."""
import asyncio
import time

import pytest


def test_parallel_reservations_share_single_prefetch_and_maintenance_is_exclusive(monkeypatch):
    import compute_plane as cp
    for name in ("_reservations", "_prefetch_reservations", "_started_reservations",
                 "_parallel_reservations", "_parallel_pending", "_queue_waiters"):
        monkeypatch.setattr(cp,name,{})
    conn=cp.NodeConnection(ws=None,node_id="worker",prefetch_capable=True,
                           runtime_capable=True,concurrency_capable=True,
                           parallel_slots=2,parallel_ready_models=frozenset({"a","b","c"}),resident_models=frozenset({"a","b","c"}))
    monkeypatch.setattr(cp,"_connections",{"worker":conn})
    def pool(mid):
        return [{"node_id":"worker","model":mid}]
    async def run():
        a=await cp._reserve_pool(pool("a"),timeout=1,inference=True)
        cp._started_reservations[a[1]]=(conn,"a")
        b=await cp._reserve_pool(pool("b"),timeout=1,inference=True)
        cp._started_reservations[b[1]]=(conn,"b")
        assert not a[3] and not b[3]
        c=await cp._reserve_pool(pool("c"),timeout=1,inference=True)
        assert c[3]
        assert cp.queue_status()["reserved"]==2
        assert cp.queue_status()["prefetch_reserved"]==1
        with pytest.raises(cp.ComputeQueueError):
            await cp._reserve_pool(pool("a"),timeout=0,inference=True)
        with pytest.raises(cp.ComputeQueueError):
            await cp._reserve_pool(pool("c"),timeout=0,allow_prefetch=False)
        cp._release("worker",b[1])
        assert cp.queue_status()["reserved"]==1
        assert cp.queue_status()["prefetch_reserved"]==1
        cp._release("worker",c[1])
        cp._release("worker",a[1])
        assert not cp._node_reserved("worker")
    asyncio.run(run())


def test_idle_worker_preferred_to_parallel_and_legacy_default(monkeypatch):
    import compute_plane as cp
    for name in ("_reservations", "_prefetch_reservations", "_started_reservations",
                 "_parallel_reservations", "_parallel_pending", "_queue_waiters"):
        monkeypatch.setattr(cp,name,{})
    a=cp.NodeConnection(ws=None,node_id="a",prefetch_capable=True,runtime_capable=True,
                        concurrency_capable=True,parallel_slots=2,parallel_ready_models=frozenset({"a","b"}),resident_models=frozenset({"a","b"}))
    b=cp.NodeConnection(ws=None,node_id="b")
    monkeypatch.setattr(cp,"_connections",{"a":a,"b":b})
    async def run():
        first=await cp._reserve_pool([{"node_id":"a","model":"a"}],timeout=1,inference=True)
        cp._started_reservations[first[1]]=(a,"a")
        second=await cp._reserve_pool([{"node_id":"a","model":"b"},{"node_id":"b","model":"b"}],timeout=1,inference=True)
        assert second[0]["node_id"]=="b"
        assert cp._reservations["b"]==second[1]
        cp._release("a",first[1])
        cp._release("b",second[1])
    asyncio.run(run())


def test_stale_ready_telemetry_does_not_grant_parallel_slot(monkeypatch):
    import compute_plane as cp
    for name in ("_reservations", "_prefetch_reservations", "_started_reservations",
                 "_parallel_reservations", "_parallel_pending", "_queue_waiters"):
        monkeypatch.setattr(cp,name,{})
    conn=cp.NodeConnection(ws=None,node_id="worker",prefetch_capable=True,
                           runtime_capable=True,concurrency_capable=True,
                           parallel_slots=2,parallel_ready_models=frozenset({"a","b"}),resident_models=frozenset({"a","b"}),
                           last_telemetry_at=time.monotonic()-31)
    monkeypatch.setattr(cp,"_connections",{"worker":conn})
    async def run():
        a=await cp._reserve_pool([{"node_id":"worker","model":"a"}],timeout=1,inference=True)
        assert cp._reservations["worker"]==a[1]
        cp._started_reservations[a[1]]=(conn,"a")
        with pytest.raises(cp.ComputeQueueError):
            await cp._reserve_pool([{"node_id":"worker","model":"b"}],timeout=0,inference=True)
        cp._release("worker",a[1])
    asyncio.run(run())
