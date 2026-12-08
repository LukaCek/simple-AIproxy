import pytest
from worker.inference_slots import Run, SlotManager, concurrency_limit


def offer(manager, id, model, *, extra=10, ready=("a", "b", "c"), ram=100, now=0, prefetch=True):
    return manager.offer(Run(id, model, extra, 10), ready=ready,
                         ram_headroom=ram, now=now, allow_prefetch=prefetch)


@pytest.mark.parametrize("setting,cpu,threads,expected", [
    ("1", 10, 2, 1), ("auto", 4, 2, 2), ("4", 1, 1, 1),
    (4, 10, 2, 4), ("auto", 4, 4, 1),
])
def test_cpu_bound(setting, cpu, threads, expected):
    assert concurrency_limit(setting, cpu, threads) == expected


@pytest.mark.parametrize("setting,cpu,threads", [
    ("5", 4, 1), (True, 4, 1), ("auto", 0, 1), ("auto", 4, 5),
])
def test_bad_configuration(setting, cpu, threads):
    with pytest.raises(ValueError):
        concurrency_limit(setting, cpu, threads)


def test_two_distinct_active_one_shared_prefetch():
    m = SlotManager("2", cpu_budget=4, threads_per_run=2)
    assert offer(m, "1", "a") == "active"
    assert offer(m, "2", "b") == "active"
    assert offer(m, "3", "c") == "prefetch"
    assert offer(m, "4", "a") == "unavailable"
    assert m.protected_models == {"a", "b", "c"}
    assert m.snapshot()["threads_reserved"] == 4
    assert m.release("1").id == "1"
    assert m.promote(ready={"b", "c"}, ram_headroom=100, now=1)[0] == "active"
    assert set(m.active) == {"2", "3"}
    assert m.release("1") is None


def test_same_model_cannot_run_twice():
    m = SlotManager(2, cpu_budget=4, threads_per_run=2)
    assert offer(m, "1", "a") == "active"
    assert offer(m, "2", "a") == "prefetch"
    assert m.promote(ready={"a"}, ram_headroom=100, now=1) == ("waiting", None)
    assert m.release("1").model == "a"
    assert m.promote(ready={"a"}, ram_headroom=100, now=1)[1].id == "2"


def test_ram_and_readiness_fail_closed():
    m = SlotManager(2, cpu_budget=4, threads_per_run=2)
    assert offer(m, "1", "a", extra=60) == "active"
    assert offer(m, "2", "b", extra=50, prefetch=False) == "unavailable"
    assert offer(m, "3", "c", ready={"a", "b"}) == "unavailable"
    assert offer(m, "4", "b", ram=None) == "unavailable"
    assert offer(m, "5", "b", extra=50) == "prefetch"
    assert m.promote(ready={"a", "b"}, ram_headroom=100, now=1) == ("waiting", None)
    m.release("1")
    assert m.promote(ready={"b"}, ram_headroom=100, now=1)[0] == "active"


def test_cancel_deadline_and_no_replay():
    m = SlotManager()
    assert offer(m, "1", "a") == "active"
    assert offer(m, "2", "b") == "prefetch"
    assert m.cancel_pending("2").id == "2"
    assert offer(m, "2", "b") == "duplicate"
    assert offer(m, "3", "b") == "prefetch"
    assert m.release("1").id == "1"
    assert m.promote(ready={"b"}, ram_headroom=100, now=10)[0] == "rejected"
    assert offer(m, "1", "a") == "duplicate"


def test_disconnect_fences_and_keeps_active_cleanup_ownership():
    m = SlotManager(2, cpu_budget=4, threads_per_run=2)
    assert offer(m, "1", "a") == "active"
    assert offer(m, "2", "b") == "active"
    assert offer(m, "3", "c") == "prefetch"
    active, pending = m.fence()
    assert {r.id for r in active} == {"1", "2"}
    assert pending.id == "3"
    assert offer(m, "4", "c") == "closed"
    assert m.promote(ready={"c"}, ram_headroom=100, now=1) == ("empty", None)
    m.release("1")
    assert set(m.active) == {"2"}
    assert m.snapshot()["fenced"]
