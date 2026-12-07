import asyncio
from types import SimpleNamespace


def test_smart_preload_preserves_request_priority_and_last_warm_replica(monkeypatch):
    import compute_plane as cp

    small, large = "qwen35-0.8b-q4", "qwen35-9b-q4"
    monkeypatch.setattr(cp, "_smart_preload_demand", {small: cp.time.monotonic()})
    monkeypatch.setattr(cp, "_smart_preload_attempts", {})
    monkeypatch.setattr(cp, "_reservations", {})
    monkeypatch.setattr(cp, "_prefetch_reservations", {})
    monkeypatch.setattr(cp, "_queue_waiters", {})
    monkeypatch.setattr(cp, "_wait_timeout", lambda: 60)
    policy = {"models": [small, large]}
    monkeypatch.setattr(cp, "_model_policy", lambda: policy)
    monkeypatch.setattr(cp, "_node_policy", lambda *_: policy)
    conn = SimpleNamespace(closed=False, last_telemetry_at=cp.time.monotonic(),
                           smart_preload_capable=True)
    connections = {"canary": conn}
    monkeypatch.setattr(cp, "_connections", connections)
    models = {"loaded_models": [{"model": large, "ready": True}],
              "max_loaded_models": 2, "installed": [small, large],
              "capabilities": {small: {"status": "supported", "benchmark": {"load_seconds": 2}}}}
    node = {"revoked": False, "allow_private": True, "models": models,
            "hardware": {"memory_available_bytes": 8 * 1024**3}}
    monkeypatch.setattr(cp, "_record", lambda _: node)
    monkeypatch.setattr(cp, "_public_node", lambda row: row)
    calls = []

    async def dispatch(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(cp, "_dispatch", dispatch)
    asyncio.run(cp._smart_preload_once())
    assert not calls  # only ready copy of large
    connections["spare"] = conn
    cp._queue_waiters["customer"] = True
    asyncio.run(cp._smart_preload_once())
    assert not calls
    cp._queue_waiters.clear()
    asyncio.run(cp._smart_preload_once())
    assert calls == [(("canary", {"type": "command", "action": "smart_preload",
                                 "model": small, "timeout_seconds": 15}),
                      {"timeout": 25, "idle_only": True})]
    asyncio.run(cp._smart_preload_once())
    assert len(calls) == 1  # retry backoff


def test_speculative_runtime_never_evicts():
    import pytest
    from worker.runtime_manager import Runtime, RuntimeManager
    from types import SimpleNamespace

    gib = 1024**3
    manager = RuntimeManager(2, 18228, lambda: 5*gib, lambda: 4*gib,
                             lambda: 2*gib, lambda: gib//4)
    resident = Runtime("hot", 18228, ("hot",), 2*gib, 3*gib,
                       process=SimpleNamespace(returncode=None), ready=True)
    manager.entries["hot"] = resident

    async def unexpected(*_):
        pytest.fail("Speculation should not start or evict a runtime")

    async def run():
        with pytest.raises(RuntimeError, match="Smart preload would displace"):
            await manager.load("cold", ("cold",), gib, 2*gib, False, unexpected,
                               unexpected, unexpected, evict=False)
        assert manager.get("hot") is resident
        assert manager.evictions == 0

    asyncio.run(run())
