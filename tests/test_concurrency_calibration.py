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


def test_auto_calibration_scheduler_respects_idle_trust_and_proxy_off(monkeypatch):
    import time
    import compute_plane as cp
    a,b="qwen35-0.8b-q4","qwen35-2b-q4"
    pair=(a,b)
    config={"compute_concurrency_mode":"auto"}
    monkeypatch.setattr(cp.core,"config_data",config)
    conn=cp.NodeConnection(ws=None,node_id="worker",concurrency_capable=True,auto_concurrency=True,
                           parallel_slots=1,parallel_ready_models=frozenset(pair),
                           connected_at=time.monotonic()-120)
    monkeypatch.setattr(cp,"_connections",{"worker":conn})
    for key in ("_queue_waiters","_reservations","_prefetch_reservations",
                "_parallel_reservations","_parallel_pending","_calibration_attempts","_smart_preload_demand"):
        monkeypatch.setattr(cp,key,{})
    monkeypatch.setattr(cp,"_wait_timeout",lambda:60)
    state={"revoked":False,"allow_private":False,
           "models":{"busy":False,"running_tasks":0,"capabilities":{
               m:{"status":"supported","benchmark":{"generation_tps":20}} for m in pair}},
           "hardware":{"memory_limit_bytes":LIMIT}}
    monkeypatch.setattr(cp,"_record",lambda _:state)
    monkeypatch.setattr(cp,"_public_node",lambda row:row)
    calls=[]
    events=[]
    async def dispatch(*args,**kwargs):
        calls.append((args,kwargs))
        r=report()
        r["models"]=list(pair)
        return {"calibration":r}
    monkeypatch.setattr(cp,"_dispatch",dispatch)
    monkeypatch.setattr(cp,"_event",lambda *a,**k:events.append((a,k)))
    async def run():
        await cp._auto_calibrate_once()
        assert not calls
        state["allow_private"]=True
        config["compute_concurrency_mode"]="off"
        await cp._auto_calibrate_once()
        assert not calls
        config["compute_concurrency_mode"]="auto"
        cp._queue_waiters["customer"]=True
        await cp._auto_calibrate_once()
        assert not calls
        cp._queue_waiters.clear()
        cp._smart_preload_demand[a]=time.monotonic()
        await cp._auto_calibrate_once()
        assert not calls
        cp._smart_preload_demand.clear()
        await cp._auto_calibrate_once()
        assert len(calls)==1 and events
        assert conn.calibration["approved"]
        assert calls[0][1]["idle_only"] is True
        assert cp._effective_parallel_slots(conn,time.monotonic())==1
        conn.worker_calibrated_models=set(pair)
        conn.parallel_slots=2
        assert cp._effective_parallel_slots(conn,time.monotonic())==2
        config["compute_concurrency_mode"]="off"
        assert cp._effective_parallel_slots(conn,time.monotonic())==1
        await cp._auto_calibrate_once()
        assert len(calls)==1
    asyncio.run(run())
