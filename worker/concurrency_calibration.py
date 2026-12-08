"""Bounded synthetic pair calibration. Pure scoring is shared with the proxy.

Compare actual equal output lengths and end-to-end wall time, not the sum of
per-process instantaneous rates. No user prompts, outputs or credentials.
"""
import asyncio
import math
import time

TOKENS = 12
ROUNDS = 2
MIN_GAIN = 1.15
MIN_INDIVIDUAL_RATE = 0.60
TTL = 3600
BUDGET = 20


def _seconds(value):
    return type(value) in (float, int) and math.isfinite(value) and 0 < value <= BUDGET


def evaluate(report, pair, limit):
    """Validate untrusted bounded measurements and recompute the decision."""
    if not isinstance(report, dict) or report.get("models") != list(pair):
        return None
    peak = report.get("peak_bytes")
    if type(limit) is not int or limit <= 0 or type(peak) is not int or not 0 < peak <= limit * 0.9:
        return None
    rounds = report.get("rounds")
    if not isinstance(rounds, list) or len(rounds) != ROUNDS:
        return None
    ratios, per_model, serial, parallel = [], [], [], []
    for row in rounds:
        if not isinstance(row, dict):
            return None
        a, b, wall = row.get("serial"), row.get("parallel"), row.get("wall")
        if (not isinstance(a, list) or not isinstance(b, list) or len(a)!=2 or len(b)!=2
                or not all(_seconds(v) for v in a+b) or not _seconds(wall)
                or not isinstance(row.get("counts"),list)
                or len(row["counts"])!=4
                or any(type(n) is not int or n!=TOKENS for n in row["counts"])
                or not max(b) <= wall <= sum(b)+0.25):
            return None
        serial.append(2*TOKENS/sum(a))
        parallel.append(2*TOKENS/wall)
        ratios.append(sum(a)/wall)
        per_model.append(min(x/y for x,y in zip(a,b)))
    return {"models":list(pair),"serial_tps":round(sum(serial)/ROUNDS,3),
            "parallel_tps":round(sum(parallel)/ROUNDS,3),
            "minimum_gain":round(min(ratios),3),
            "minimum_individual_ratio":round(min(per_model),3),
            "peak_bytes":peak,"approved":min(ratios)>=MIN_GAIN and min(per_model)>=MIN_INDIVIDUAL_RATE}


async def measure(pair, probe, memory_used, limit, *, budget=BUDGET):
    """Probe returns (actual output token count, elapsed seconds).

    The caller owns exclusive maintenance admission and must stop affected
    backends on interrupted/uncertain probes before releasing the lease.
    """
    peak = memory_used()
    if type(peak) is not int or peak <= 0 or peak > limit*0.9:
        raise RuntimeError("Unknown or insufficient calibration memory headroom")

    async def monitor():
        nonlocal peak
        while True:
            used=memory_used()
            if type(used) is not int or used <= 0 or used > limit*0.9:
                raise RuntimeError("Calibration memory safety margin")
            peak=max(peak,used)
            await asyncio.sleep(.1)

    async def one(mid):
        count,elapsed=await probe(mid)
        if type(count) is not int or count!=TOKENS or not _seconds(elapsed):
            raise RuntimeError("Incomplete calibration sample")
        return count,elapsed

    async def rounds():
        rows=[]
        for i in range(ROUNDS):
            serial={}
            for mid in (pair if i==0 else tuple(reversed(pair))):
                serial[mid]=await one(mid)
            started=time.monotonic()
            async with asyncio.TaskGroup() as group:
                tasks=[group.create_task(one(mid)) for mid in pair]
            wall=time.monotonic()-started
            samples=[t.result() for t in tasks]
            rows.append({"serial":[serial[mid][1] for mid in pair],
                         "parallel":[v[1] for v in samples],"wall":wall,
                         "counts":[serial[mid][0] for mid in pair]+[v[0] for v in samples]})
        return rows

    async with asyncio.timeout(budget):
        async with asyncio.TaskGroup() as group:
            monitor_task=group.create_task(monitor())
            try:
                rows=await rounds()
            finally:
                monitor_task.cancel()
    used=memory_used()
    if type(used) is not int or used <= 0:
        raise RuntimeError("Unknown final memory usage")
    return {"models":list(pair),"rounds":rows,"peak_bytes":max(peak,used)}
