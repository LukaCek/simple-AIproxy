"""Compute scheduler regressions: selection never changes the requested model."""
import asyncio

import compute_scheduler as scheduler
import compute_plane


def candidate(node, model="qwen35-2b-q4", prompt=20, gen=5, warm=True, busy=False):
    return {"api_mode": "compute_worker", "name": node, "node_id": node,
            "model": model, "compute_metrics": {"warm": warm, "busy": busy,
                                                "benchmark": {"prompt_tps": prompt,
                                                              "generation_tps": gen,
                                                              "load_seconds": 8}}}


def test_measured_fast_worker_wins_for_same_model():
    slow = candidate("arm", gen=2)
    fast = candidate("x86", gen=16)
    chosen = scheduler.order_candidates([slow, fast],
                 {"messages": [{"role": "user", "content": "Hi"}], "max_tokens": 128})
    assert [c["name"] for c in chosen] == ["x86", "arm"]
    assert {c["model"] for c in chosen} == {"qwen35-2b-q4"}


def test_warm_and_idle_preferred_and_cloud_positions_unchanged():
    cold = candidate("cold", gen=10, warm=False)
    warm = candidate("warm", gen=10)
    cloud = {"api_mode": "openai_chat_completions", "name": "cloud"}
    out = scheduler.order_candidates([cold, cloud, warm], {"messages": [], "max_tokens": 1})
    assert [c["name"] for c in out] == ["warm", "cloud", "cold"]
    busy = candidate("busy", gen=100, busy=True)
    assert scheduler.order_candidates([busy, warm], {"messages": []})[0]["name"] == "warm"


def test_untrusted_or_missing_telemetry_is_not_treated_as_fast():
    unknown = candidate("unknown")
    unknown["compute_metrics"]["benchmark"] = {"generation_tps": float("nan"), "prompt_tps": -100}
    fast = candidate("fast", gen=100, prompt=100)
    assert scheduler.order_candidates([unknown, fast], {"messages": []})[0]["name"] == "fast"
    assert scheduler.estimate_tokens({"messages": [{"role": "user", "content": "Hello"}]})[0] > 0


def test_wait_limit_is_bounded(monkeypatch):
    monkeypatch.setenv("AIPROXY_COMPUTE_QUEUE_WAIT_SECONDS", "50")
    assert compute_plane._wait_timeout() == 50.0
    monkeypatch.setenv("AIPROXY_COMPUTE_QUEUE_WAIT_SECONDS", "600")
    assert compute_plane._wait_timeout() == 600.0
    for invalid in ("nan", "inf", "601", "9000", "-1", "oops"):
        monkeypatch.setenv("AIPROXY_COMPUTE_QUEUE_WAIT_SECONDS", invalid)
        assert compute_plane._wait_timeout() == 300.0


def test_atomic_single_slot_reservation_and_release():
    async def run():
        node = "compute-test-single-slot"
        compute_plane._connections[node] = compute_plane.NodeConnection(ws=None,node_id=node)
        pool=[candidate(node)]

        async def claim():
            try:
                _,token,_,prefetch,_=await compute_plane._reserve_pool(pool,timeout=0)
                assert not prefetch
                return token
            except compute_plane.ComputeQueueError as exc:
                assert exc.reason=="wait_timeout"
                return None

        try:
            a,b=await asyncio.gather(claim(),claim())
            assert (a is None)!=(b is None)
            claimed=a or b
            assert node in compute_plane._reservations
            compute_plane._release(node,"wrong-owner")
            assert compute_plane._reservations[node]==claimed
            compute_plane._release(node,claimed)
            assert node not in compute_plane._reservations
            again=await claim()
            assert again
            compute_plane._release(node,again)
        finally:
            compute_plane._connections.pop(node,None)
            compute_plane._reservations.pop(node,None)
    asyncio.run(run())


def test_service_estimate_requires_real_benchmark_and_accounts_for_load():
    from compute_scheduler import service_estimate
    p={"messages":[{"role":"user","content":"hello"}],"max_tokens":20}
    assert service_estimate({},p,warm=True) is None
    e={"compute_metrics":{"benchmark":{"prompt_tps":10,"generation_tps":5,"load_seconds":30}}}
    assert service_estimate(e,p,warm=False)==service_estimate(e,p,warm=True)+30

def test_observed_remaining_requires_fresh_matching_evidence():
    from compute_scheduler import observed_remaining
    assert observed_remaining([(99,100)]*7,10,100) is None
    assert observed_remaining([(99,100)]*8,10,100)==90
    assert observed_remaining([(99,5)]*8,10,100) is None
    assert observed_remaining([(99,100)]*8,10,3700) is None


def test_measured_service_and_conditional_residual():
    from compute_scheduler import measured_service,predicted_remaining
    samples=[(99,10),(98,20),(97,30),(96,40),(95,50),(94,60)]
    assert measured_service(samples,100)==40
    assert measured_service(samples[:3],100) is None
    assert predicted_remaining(samples,20,100,10)==30
    assert predicted_remaining(samples,50,100,80)==30
    assert predicted_remaining(samples,100,100,80) is None
    assert measured_service(samples,4000) is None
