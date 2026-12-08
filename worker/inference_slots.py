"""Session-local admission primitives for concurrent compute inference.

No I/O or awaits here: callers must serialize decisions and make terminal
release conditional on backend cleanup. The caller owns protocol admission.
A resident model can own only one active run; the single waiting envelope
is shared by the entire worker. Memory charges are *incremental* above
the existing runtime residency ledger, not the model file size again.
"""
from dataclasses import dataclass
import math


def concurrency_limit(setting, cpu_budget, threads_per_run):
    """Conservative static upper bound, not a promise of free RAM."""
    if type(cpu_budget) is not int or cpu_budget < 1:
        raise ValueError("invalid CPU budget")
    if type(threads_per_run) is not int or not 1 <= threads_per_run <= cpu_budget:
        raise ValueError("invalid per-run thread budget")
    if setting == "auto":
        requested = 4
    elif type(setting) is int and 1 <= setting <= 4:
        requested = setting
    elif isinstance(setting, str) and setting in ("1", "2", "3", "4"):
        requested = int(setting)
    else:
        raise ValueError("concurrency must be 1..4 or auto")
    return min(requested, cpu_budget // threads_per_run)


@dataclass(frozen=True)
class Run:
    id: str
    model: str
    extra_bytes: int
    deadline: float

    def __post_init__(self):
        if not isinstance(self.id, str) or not self.id or len(self.id) > 128:
            raise ValueError("invalid run ID")
        if not isinstance(self.model, str) or not self.model:
            raise ValueError("invalid model")
        if type(self.extra_bytes) is not int or self.extra_bytes < 0:
            raise ValueError("invalid incremental RAM reservation")
        if not isinstance(self.deadline, (float, int)) or not math.isfinite(self.deadline):
            raise ValueError("invalid admission deadline")


class SlotManager:
    """One instance per negotiated session; callers hold their admission lock.

    A reservation is retained during cancellation until the backend has
    stopped. A fenced ledger rejects new work and promotion; the caller
    still owns cleanup of every returned active run. No automatic replay.
    """
    def __init__(self, setting="1", *, cpu_budget=1, threads_per_run=1, shared_cpu=False):
        self.maximum = concurrency_limit(setting, cpu_budget, 1 if shared_cpu else threads_per_run)
        if not 1 <= threads_per_run <= cpu_budget:
            raise ValueError("invalid per-run thread budget")
        self.shared_cpu = shared_cpu
        self.threads_per_run = threads_per_run
        self.active = {}
        self.pending = None
        self.seen = set()
        self.closed = False

    @property
    def protected_models(self):
        models = {r.model for r in self.active.values()}
        if self.pending is not None:
            models.add(self.pending.model)
        return frozenset(models)

    @property
    def reserved_bytes(self):
        return sum(r.extra_bytes for r in self.active.values())

    def _fits(self, run, ready, ram_headroom, now):
        return (not self.closed and now < run.deadline
                and len(self.active) < self.maximum
                and run.model in ready
                and all(r.model != run.model for r in self.active.values())
                and type(ram_headroom) is int and ram_headroom >= 0
                and self.reserved_bytes + run.extra_bytes <= ram_headroom)

    def offer(self, run, *, ready, ram_headroom, now, allow_prefetch=False):
        if self.closed:
            return "closed"
        if run.id in self.seen:
            return "duplicate"
        if now >= run.deadline:
            return "expired"
        # Bound replay tracking without accepting old IDs after eviction.
        # The integration must drain and renegotiate when exhausted.
        if len(self.seen) >= 65536:
            return "session_exhausted"
        if self.pending is None and self._fits(run, ready, ram_headroom, now):
            self.active[run.id] = run
            self.seen.add(run.id)
            return "active"
        # Only ready models can wait locally, with an active job to free
        # capacity. No second pending envelope or speculative cold loading.
        if (allow_prefetch and self.active and self.pending is None
                and run.model in ready and type(ram_headroom) is int
                and ram_headroom >= run.extra_bytes):
            self.pending = run
            self.seen.add(run.id)
            return "prefetch"
        return "unavailable"

    def release(self, run_id):
        """Call only after terminal completion and confirmed backend cleanup."""
        return self.active.pop(run_id, None)

    def cancel_pending(self, run_id):
        if self.pending is not None and self.pending.id == run_id:
            run, self.pending = self.pending, None
            return run
        return None

    def promote(self, *, ready, ram_headroom, now):
        """Return (status, run). No promotion on stale or fenced sessions."""
        run = self.pending
        if run is None:
            return "empty", None
        if self.closed or now >= run.deadline or run.model not in ready:
            self.pending = None
            return "rejected", run
        if not self._fits(run, ready, ram_headroom, now):
            return "waiting", None
        self.pending = None
        self.active[run.id] = run
        return "active", run

    def fence(self):
        self.closed = True
        pending, self.pending = self.pending, None
        return tuple(self.active.values()), pending

    def snapshot(self):
        return {"maximum": self.maximum, "active": len(self.active),
                "prefetch": int(self.pending is not None),
                "threads_reserved": None if self.shared_cpu else len(self.active) * self.threads_per_run,
                "incremental_ram_reserved": self.reserved_bytes,
                "fenced": self.closed}
