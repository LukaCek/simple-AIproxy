import asyncio
import copy
import pytest
from worker.concurrency_calibration import TOKENS, evaluate, measure
from worker.inference_slots import SlotManager

PAIR=("a","b")
LIMIT=10*1024**3

def report(serial=(2.,2.),parallel=(2.8,2.8),wall=2.9):
    return {"models":list(PAIR),"peak_bytes":LIMIT//2,
            "rounds":[{"serial":list(serial),"parallel":list(parallel),"wall":wall,
                       "counts":[TOKENS]*4} for _ in range(2)]}

def test_aggregate_gain_not_sum_of_instantaneous_rates():
    assert evaluate(report(),PAIR,LIMIT)["approved"]
    assert not evaluate(report(parallel=(4.,4.),wall=4.),PAIR,LIMIT)["approved"]
    assert not evaluate(report(parallel=(3.6,1.),wall=3.6),PAIR,LIMIT)["approved"]

def test_invalid_or_unrepresentative_samples_never_approve():
    for key,value in (("peak_bytes",LIMIT),("peak_bytes",None),("models",["b","a"]),("rounds",[])):
        r=report()
        r[key]=value
        assert evaluate(r,PAIR,LIMIT) is None
    r=report()
    r["rounds"][0]["counts"][0]=1
    assert evaluate(r,PAIR,LIMIT) is None
    r=report()
    r["rounds"][0]["wall"]=float("nan")
    assert evaluate(r,PAIR,LIMIT) is None

def test_both_rounds_have_to_win():
    r=report()
    r["rounds"][1]={"serial":[2.,2.],"parallel":[4.,4.],"wall":4.,"counts":[TOKENS]*4}
    assert not evaluate(r,PAIR,LIMIT)["approved"]

def test_measure_runs_serial_and_parallel_equal_work():
    async def run():
        active=0
        peak=0
        async def probe(mid):
            nonlocal active,peak
            active+=1
            peak=max(peak,active)
            try:
                await asyncio.sleep(.02)
                return TOKENS,.02
            finally:
                active-=1
        r=await measure(PAIR,probe,lambda:LIMIT//2,LIMIT,budget=2)
        assert peak==2 and active==0
        assert len(r["rounds"])==2 and all(x["counts"]==[TOKENS]*4 for x in r["rounds"])
    asyncio.run(run())

def test_probe_timeout_cancels_both_coroutines():
    async def run():
        active=0
        async def probe(mid):
            nonlocal active
            active+=1
            try:
                await asyncio.sleep(5)
                return TOKENS,5.
            finally:
                active-=1
        with pytest.raises(TimeoutError):
            await measure(PAIR,probe,lambda:LIMIT//2,LIMIT,budget=.03)
        assert active==0
    asyncio.run(run())

def test_shared_cgroup_budget_keeps_full_sequential_thread_count():
    m=SlotManager(2,cpu_budget=4,threads_per_run=4,shared_cpu=True)
    assert m.maximum==2 and m.threads_per_run==4
    assert m.snapshot()["threads_reserved"] is None

def test_proxy_requires_matching_session_calibration():
    import time
    import compute_plane as cp
    c=cp.NodeConnection(ws=None,node_id="worker",concurrency_capable=True,auto_concurrency=True,
                        parallel_slots=2,parallel_ready_models=frozenset(PAIR))
    now=time.monotonic()
    assert not cp._parallel_ready(c,"a",now)
    c.calibration=evaluate(report(),PAIR,LIMIT)
    c.calibration_until=now+100
    c.worker_calibrated_models={"a","b"}
    assert cp._parallel_ready(c,"a",now)
    assert not cp._parallel_ready(c,"c",now)
    c.worker_calibrated_models={"a"}
    assert not cp._parallel_ready(c,"a",now)
    c.worker_calibrated_models={"a","b"}
    assert not cp._parallel_ready(c,"a",now+101)
