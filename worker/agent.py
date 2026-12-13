"""SimpleAI CPU worker: outbound WSS, bounded local llama.cpp process."""
import asyncio
from collections import OrderedDict
import base64
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import time
from urllib.parse import urlsplit, urlunsplit

import httpx
from websockets.asyncio.client import connect
from compute_catalog import CATALOG, BUILTIN_CATALOG, MAX_CATALOG_MODELS, validate_model_entry
from compute_worker_diagnostics import (backend_error_code, error_code,
                                        backend_exit_diagnostic, cgroup_oom_kills,
                                        cgroup_memory_metrics, websocket_close_code,
                                        validate as validate_diagnostic)
from compute_worker_snapshot import (STATUS_FILE, write_snapshot, cgroup_cpu_usage,
                                     cgroup_memory_used, llama_server_process, cpu_percent,
                                     active_slot_counter, token_rate)
from compute_worker_storage import (disk_limit_bytes, used_bytes, install_model, remove_model, verify_model, target_path, prune_to_limit)
from worker.runtime_manager import RuntimeManager, parse_limit
from worker.cpu_profile import local_cpu_profile
from worker.inference_slots import Run, SlotManager
from worker.concurrency_calibration import TOKENS, TTL, BUDGET, evaluate, measure

DATA = Path(os.getenv("WORKER_DATA_DIR", "/data"))
MODELS = Path(os.getenv("WORKER_MODEL_DIR", "/models"))
IDENTITY = DATA / "identity.json"
PORT = 18228
PROXY = os.environ["SIMPLEAI_PROXY_URL"].rstrip("/")
TOKEN = os.getenv("WORKER_ENROLLMENT_TOKEN", "")
NAME = os.getenv("WORKER_NAME", platform.node())[:80]
# Qwen3.5 small models can spend a short response entirely on reasoning.
# Default to reasoning ON; the proxy can override individual requests.
REASONING_MODE = os.getenv("WORKER_REASONING", "on").strip().lower()
if REASONING_MODE not in {"on", "off", "auto"}:
    raise ValueError("WORKER_REASONING must be on, off, or auto")
DISK_LIMIT_BYTES = disk_limit_bytes(os.getenv("WORKER_DISK_LIMIT_GB", "8"))

UPDATE_SIGNAL_FILE = "host-update-request.json"
CPU_PROFILE = local_cpu_profile()
BACKEND_REVISION = os.getenv("WORKER_BUILD_REVISION", "local-dev")[:64] + ":" + CPU_PROFILE


def queue_host_update_notice(revision: object) -> bool:
    """Persist a release hint for the host listener; NEVER run Docker here.

    The message comes from our authenticated proxy WSS connection. Its only
    actionable field is a 40-character commit SHA, not a URL or command.
    """
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        return False
    if revision == os.getenv("WORKER_BUILD_REVISION"):
        return False
    path = DATA / UPDATE_SIGNAL_FILE
    try:
        if path.exists():
            try:
                previous = json.loads(path.read_text(encoding="ascii"))
                if isinstance(previous, dict) and previous.get("revision") == revision:
                    return True
            except (OSError, ValueError, TypeError):
                # A corrupt/partial prior signal must never prevent a new one.
                pass
        import tempfile
        with tempfile.NamedTemporaryFile(mode="w", encoding="ascii",
                                         prefix=".host-update-request.",
                                         suffix=".tmp", dir=DATA, delete=False) as output:
            tmp = Path(output.name)
            json.dump({"revision": revision}, output)
            output.write("\n")
        try:
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        return True
    except (OSError, ValueError, TypeError):
        return False



_HOST_UPDATE_RESULTS = frozenset({
    "unknown", "checking", "up_to_date", "updated", "updated_unverified", "deferred",
    "blocked", "rolled_back", "failed",
})
_HOST_UPDATE_ERRORS = frozenset({
    "none", "registry_unavailable", "release_invalid",
    "health_check_failed", "rollback_failed", "config_invalid", "drain_unavailable", "drain_timeout", "inference_unverified", "inference_check_failed",
})
_HOST_UPDATE_SOURCES = frozenset({"proxy", "scheduled_or_manual", "host"})


def read_host_updater_status():
    """Read only bounded host-written metadata from /data, never raw logs."""
    path = DATA / "host-updater-status.json"
    try:
        if path.stat().st_size > 1024:
            return None
        report = json.loads(path.read_text(encoding="ascii"))
        if not isinstance(report, dict) or report.get("schema") != 1:
            return None
        result = report.get("last_result")
        error = report.get("last_error")
        source = report.get("last_source")
        if (not isinstance(result, str) or result not in _HOST_UPDATE_RESULTS or
                not isinstance(error, str) or error not in _HOST_UPDATE_ERRORS or
                not isinstance(source, str) or source not in _HOST_UPDATE_SOURCES):
            return None
        if type(report.get("listener_active")) is not bool or type(report.get("timer_enabled")) is not bool:
            return None
        now = int(time.time())
        times = {}
        for key in ("reported_at", "last_check_at", "last_success_at", "last_failure_at"):
            value = report.get(key)
            if type(value) is not int or not 0 <= value <= now + 3600:
                return None
            times[key] = value
        revision = report.get("implementation_revision")
        return {"schema": 1, "implementation_revision": revision if type(revision) is int and 1 <= revision <= 999999 else 1,
                **times, "self_update_enabled": report.get("self_update_enabled") is True,
                "self_update_state": report.get("self_update_state") if report.get("self_update_state") in ("current", "installed", "download_failed", "rejected", "rolled_back", "deferred") else "not_configured",
                "bootstrap_revision": report.get("bootstrap_revision") if type(report.get("bootstrap_revision")) is int and 0 <= report["bootstrap_revision"] <= 999999 else 0,
                "bootstrap_state": report.get("bootstrap_state") if report.get("bootstrap_state") in ("current", "installed", "rolled_back") else "unknown",
                "last_result": result,
                "last_error": error, "last_source": source,
                "listener_active": report["listener_active"],
                "timer_enabled": report["timer_enabled"]}
    except (OSError, ValueError, TypeError, UnicodeError):
        return None

def memory_limit():
    values = []
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            value = Path(path).read_text().strip()
            if value != "max" and 0 < int(value) < (1 << 62):
                values.append(int(value))
        except (ValueError, OSError):
            pass
    values.append(os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE"))
    return min(values)


def _reclaimable_file_cache(stat_path: str, key: str) -> int:
    """Estimate clean file-backed cache reclaimable under cgroup pressure.

    The inactive_file counter alone excludes warm GGUF mmap pages in
    active_file. When the previous llama-server exits these *clean* cached
    pages may be reclaimed for another model. Exclude shmem and dirty /
    writeback pages to avoid treating pending writes as disposable.
    Fall back to the conservative inactive_file counter if needed.
    """
    try:
        counters = {}
        for line in Path(stat_path).read_text().splitlines():
            parts = line.split()
            if len(parts) == 2:
                counters[parts[0]] = max(0, int(parts[1]))
        inactive = counters.get(key, 0)
        # cgroup v2 file includes shmem/tmpfs; v1 total_cache is analogous.
        if "file" in counters:
            file_total = counters["file"]
            shmem = counters.get("shmem", 0)
            dirty = counters.get("file_dirty", 0)
            writeback = counters.get("file_writeback", 0)
        elif "total_cache" in counters:
            file_total = counters["total_cache"]
            shmem = counters.get("total_shmem", counters.get("shmem", 0))
            dirty = counters.get("total_dirty", counters.get("dirty", 0))
            writeback = counters.get("total_writeback", counters.get("writeback", 0))
        else:
            return inactive
        return max(0, file_total - shmem - dirty - writeback)
    except (OSError, ValueError):
        return 0


def memory_details():
    limit=memory_limit()
    host = limit
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                host = int(line.split()[1]) * 1024
                break
    except (OSError, IndexError, ValueError):
        pass

    # cgroup memory.current includes reclaimable page cache from model GGUF
    # download and SHA256 verification. If counted as non-reclaimable, loading
    # Qwen 0.8B after a 2B download is falsely denied even with ample headroom.
    for usage_path, stat_path, inactive_key in (
        ("/sys/fs/cgroup/memory.current",
         "/sys/fs/cgroup/memory.stat", "inactive_file"),
        ("/sys/fs/cgroup/memory/memory.usage_in_bytes",
         "/sys/fs/cgroup/memory/memory.stat", "total_inactive_file"),
    ):
        try:
            used = int(Path(usage_path).read_text().strip())
        except (OSError, ValueError):
            continue
        if used < 0:
            continue
        inactive_file = _reclaimable_file_cache(stat_path, inactive_key)
        effective_used = max(0, used - min(used, inactive_file))
        return {"limit_bytes":limit,"host_available_bytes":host,
                "cgroup_used_bytes":used,"clean_file_cache_bytes":min(used,inactive_file),
                "effective_available_bytes":max(0,min(host,limit-effective_used))}
    return {"limit_bytes":limit,"host_available_bytes":host,
            "effective_available_bytes":max(0,min(host,limit))}


def memory_available():
    return memory_details()["effective_available_bytes"]


def model_ram_requirement(model_bytes: int) -> int:
    """Conservative RAM prediction, plus runtime/context overhead."""
    limit = memory_limit()
    reserve = min(2 * 1024**3, max(512 * 1024**2, limit // 8))
    return int(model_bytes * 1.25) + reserve


def memory_safety_margin() -> int:
    """Keep hard cgroup headroom even when a model is close to the limit."""
    return max(128 * 1024**2, min(256 * 1024**2, memory_limit() // 8))


MODEL_ERROR_RETRY_SECONDS = 60 * 60
MAX_MODEL_ERROR_RETRY_SECONDS = 24 * 60 * 60
MAX_MODEL_FAILURE_COUNT = 8


def model_retry_delay(previous):
    """Bound repeated automatic failures; success or changed policy resets state."""
    count = previous.get("failure_count", 1)
    if type(count) is not int:
        count = 1
    count = max(1, min(MAX_MODEL_FAILURE_COUNT, count))
    return min(MAX_MODEL_ERROR_RETRY_SECONDS,
               MODEL_ERROR_RETRY_SECONDS * 2 ** (count - 1))


def should_test_model(previous, *, force=False, now=None, available=None,
                      required=None, backend_revision=None):
    """Retry transient failures, but never rebenchmark verified models on every heartbeat.

    Failed/interrupted tests are eligible for a bounded hourly retry.
    Unsupported resource-limit decisions remain stable until policy/catalog
    change or an administrator explicitly requests a new test.
    """
    if not isinstance(previous, dict):
        return True
    status = previous.get("status")
    failure = previous.get("failure_reason_code")
    if status == "error" and failure == "backend_illegal_instruction" and backend_revision is not None:
        # Automated policy re-save is not a reason to crash the same backend again.
        return previous.get("failure_revision") != backend_revision
    if force:
        return True
    if status in ("supported", "unsupported"):
        return False
    if status == "error":
        current = int(time.time()) if now is None else now
        last = previous.get("tested_at")
        if type(last) is not int or last > current:
            return True
        elapsed = current - last
        if failure == "ram_available" and type(available) is int and type(required) is int:
            if available < required:
                return False
            failed_available = previous.get("failed_available_bytes")
            # Early retry only after meaningful improvement; keep backoff when
            # the same memory estimate was already wrong. Never count swap.
            if (elapsed >= 120 and type(failed_available) is int
                    and available >= failed_available + 256 * 1024**2):
                return True
        return elapsed >= model_retry_delay(previous)
    return True


def model_batch_args(limit):
    """Reduce scratch buffers on small workers without changing advertised context."""
    return ["-b", "128", "-ub", "64"] if limit <= 3 * 1024**3 else []


def cpu_count():
    cpus = os.cpu_count() or 1
    try:
        quota, period = Path("/sys/fs/cgroup/cpu.max").read_text().split()
        if quota != "max":
            cpus = min(cpus, max(1, int(quota) // int(period)))
    except (OSError, ValueError):
        pass
    return max(1, cpus)


def hardware():
    disk = shutil.disk_usage(MODELS)
    installation = os.getenv("WORKER_INSTALLATION_MODE", "unknown")
    return {
        "installation_mode": installation if installation in ("compose", "managed_linux") else "unknown",
        "cpu_profile": CPU_PROFILE,
        "arch": platform.machine(), "os": platform.system(),
        "cpus": cpu_count(), "memory_limit_bytes": memory_limit(),
        "memory_available_bytes": memory_available(),
        "disk_free_bytes": disk.free, "disk_total_bytes": disk.total,
        "version": "0.1.0", "backend": "llama.cpp-cpu",
        "catalog_protocol": 1,
        "build_revision": os.getenv("WORKER_BUILD_REVISION", "local-dev")[:64],
    }


def benchmark_metrics(data, elapsed):
    """Read actual llama.cpp timing counters. Do not invent token throughput."""
    timings = data.get("timings", {}) if isinstance(data, dict) else {}
    if not isinstance(timings, dict):
        timings = {}
    result = {"wall_seconds": round(max(0.0, min(float(elapsed), 3600.0)), 3)}
    for key, count_key, ms_key in (
        ("prompt_tps", "prompt_n", "prompt_ms"),
        ("generation_tps", "predicted_n", "predicted_ms"),
    ):
        rate_key = "prompt_per_second" if key == "prompt_tps" else "predicted_per_second"
        value = timings.get(rate_key)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value <= 0:
            n, ms = timings.get(count_key), timings.get(ms_key)
            value = n * 1000.0 / ms if (isinstance(n, (int, float)) and
                isinstance(ms, (int, float)) and not isinstance(n, bool) and
                not isinstance(ms, bool) and math.isfinite(n) and math.isfinite(ms) and n > 0 and ms > 0) else None
        if isinstance(value, (int, float)) and math.isfinite(value) and 0 < value < 1_000_000:
            result[key] = round(float(value), 3)
    return result


def model_file(mid):
    return target_path(MODELS, mid)


def verify(path, checksum):
    verify_model(path, checksum)


def download(mid, last_used=None, protected=None):
    return install_model(MODELS, mid, DISK_LIMIT_BYTES, last_used or {}, protected)


class Worker:
    def __init__(self):
        DATA.mkdir(parents=True, exist_ok=True)
        MODELS.mkdir(parents=True, exist_ok=True)
        self.process = None
        self.active = None
        self.last_load_seconds = None
        self.backend_log_task = None
        self._last_backend_exit = {}
        self._last_backend_error = {}
        self.runtime_setting = os.getenv("WORKER_MAX_LOADED_MODELS", "auto")
        if self.runtime_setting == "1" and os.getenv("WORKER_MAX_LOADED_MODELS_PINNED") != "true":
            self.runtime_setting = "auto"  # Old generated Compose stored the default as a literal 1.
        self.max_loaded_models = parse_limit(self.runtime_setting)
        # Keep the single-model implementation as an explicit rollback path.
        # Both modes retain the same inference/maintenance lock.
        self._runtime = (RuntimeManager(self.max_loaded_models,PORT,memory_limit,
                         memory_available,cgroup_memory_used,memory_safety_margin)
                         if self.max_loaded_models > 1 else None)
        self._runtime_negotiated = False
        self._reliability_negotiated = False
        # Preserve full sequential thread budget. Concurrent processes share
        # the existing hard Docker CPU quota; measured contention determines
        # whether a second slot is useful. Never modify host resource limits.
        cpu = cpu_count()
        self._inference_threads = max(1,min(int(os.getenv("WORKER_THREADS","4")),cpu))
        self._parallel_max = 2 if self._runtime is not None and cpu>=2 else 1
        self._calibration = None
        self._calibration_runtimes = ()
        self._calibration_until = 0.0
        self._auto_concurrency = False
        self._slots = None
        self._slot_lock = asyncio.Lock()
        self._parallel_session = None
        self._parallel_payloads = {}
        self._parallel_finishing = set()
        self._parallel_broken = False
        self._reconcile_pending = False
        self.lock = asyncio.Lock()
        self.write_lock = asyncio.Lock()
        self.tasks = {}
        # Negotiated with the proxy. At most one active inference and one
        # pending envelope; the runner never waits for a new proxy command
        # before promoting the pending request.
        self._prefetch_enabled = False
        self._prepared_negotiated = False
        self._prefetch_session = None
        self._prefetch_active = None
        self._prefetch_next = None
        self._prefetch_driver = None
        self._prefetch_child = None
        self._prefetch_cancel = False
        self._prefetch_terminal = False
        self._prefetch_seen = OrderedDict()
        self.policy = None
        self.policy_revision = 0
        self.policy_generation = 0
        self.reconcile_task = None
        self.last_used = {}
        self.capabilities = {}
        # Status snapshots are best-effort; quotas are still checked with
        # fresh filesystem data by storage.py before any new download.
        self._usage_cache = (0.0, 0)
        self._wss = None
        self._connected_since = 0
        self._last_disconnect_at = 0
        self._last_disconnect_code = "none"
        self._reconnect_count = 0
        self.state_path = DATA / "model-test-results.json"
        self.catalog_path = DATA / "approved-model-catalog.json"
        self._diag_path = DATA / "diagnostics.json"
        self._diag_seq = 0
        self._diag_pending = []
        self._load_diagnostics()
        self._restore_catalog()
        self.fingerprint = self._catalog_fingerprint()
        self._read_state()
        # No download is running before the worker main loop starts. Clean
        # orphaned partial downloads so a crash cannot strand the disk quota.
        for mid in CATALOG:
            part = model_file(mid).with_suffix(".part")
            if part.is_file() or part.is_symlink():
                part.unlink()
        # If an operator lowers the Compose disk budget, automatically reclaim
        # oldest cached model files before accepting more downloads.
        prune_to_limit(MODELS, DISK_LIMIT_BYTES, self.last_used)
        self.connected = False
        self.phase = "starting"
        self.current_model = None
        self.current_kind = None
        self.phase_started_at = int(time.time())
        self.job_started_at = None
        self._publish_snapshot()

    def _catalog_fingerprint(self):
        return hashlib.sha256(
            (str(DISK_LIMIT_BYTES) + ":" + str(memory_limit()) + ":" +
             str(cpu_count()) + ":" + json.dumps(CATALOG, sort_keys=True) +
             ":autotest-v3-timing-sample").encode()
        ).hexdigest()

    def _validated_catalog(self, source):
        if (not isinstance(source, dict) or not 1 <= len(source) <= MAX_CATALOG_MODELS):
            raise ValueError("Invalid remote catalog size")
        clean = {}
        for mid, definition in source.items():
            verified = validate_model_entry(mid, definition)
            if mid in BUILTIN_CATALOG and verified != BUILTIN_CATALOG[mid]:
                raise ValueError("Bundled model identity cannot be overwritten")
            clean[mid] = verified
        if not set(BUILTIN_CATALOG).issubset(clean):
            raise ValueError("Remote catalog must retain bundled models")
        return clean

    def _restore_catalog(self):
        # Retain the central admin catalog across worker container restarts.
        # This avoids re-testing unchanged models at every image update.
        try:
            if self.catalog_path.stat().st_size > 128 * 1024:
                return
            cached = json.loads(self.catalog_path.read_text(encoding="utf-8"))
            clean = self._validated_catalog(cached)
        except (OSError, ValueError, TypeError):
            return
        CATALOG.clear()
        CATALOG.update(clean)

    def _save_catalog(self):
        data = json.dumps(CATALOG, sort_keys=True, separators=(",", ":"))
        if len(data.encode("utf-8")) > 128 * 1024:
            raise ValueError("Catalog too large")
        temp = self.catalog_path.with_suffix(".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(data)
        os.replace(temp, self.catalog_path)

    def _apply_remote_catalog(self, payload):
        if payload is None:
            return False
        fresh = self._validated_catalog(payload)
        if fresh == CATALOG:
            return False
        changed = {mid for mid in set(CATALOG) | set(fresh)
                   if CATALOG.get(mid) != fresh.get(mid)}
        CATALOG.clear()
        CATALOG.update(fresh)
        # Re-test only changed/new models, retaining verified results for
        # unchanged models (also across image updates).
        for mid in changed:
            self.capabilities.pop(mid, None)
            self.last_used.pop(mid, None)
        self.fingerprint = self._catalog_fingerprint()
        self._save_catalog()
        self._save_state()
        self._publish_snapshot()
        return True

    def _publish_snapshot(self):
        """Local TUI observability only: never serialize credentials or prompts."""
        try:
            state = self.status()
            safe_capabilities = {}
            for mid, result in self.capabilities.items():
                if mid not in CATALOG or not isinstance(result, dict):
                    continue
                metric = result.get("benchmark")
                safe_metric = {}
                if isinstance(metric, dict):
                    for name in ("prompt_tps", "generation_tps", "load_seconds"):
                        value = metric.get(name)
                        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and 0 <= value < 1_000_000:
                            safe_metric[name] = round(float(value), 3)
                safe_capabilities[mid] = {
                    "status": result.get("status") if result.get("status") in
                        ("supported", "unsupported", "testing", "error") else "untested",
                    "benchmark": safe_metric,
                }
            snapshot = {
                "schema": 1, "updated_at": time.time(), "worker_name": NAME,
                "connected": self.connected, "phase": self.phase,
                "phase_started_at": self.phase_started_at,
                "job_started_at": self.job_started_at,
                "current_model": self.current_model, "current_kind": self.current_kind,
                "policy": list(self.policy or []),
                "hardware": hardware(),
                "models": {
                    "installed": state["installed"], "active": state["active"],
                    "ready": state["ready"], "busy": state["busy"],
                    "running_tasks": state["running_tasks"],
                    "prefetch_pending": state["prefetch_pending"],
                    **{k:state[k] for k in ("concurrent_max","concurrent_slots","concurrent_active","concurrent_active_models") if k in state},
                    "disk_used_bytes": state["disk_used_bytes"],
                    "disk_limit_bytes": state["disk_limit_bytes"],
                    "policy_revision": state["policy_revision"],
                    "capabilities": safe_capabilities,
                    **self._runtime_status(),
                },
            }
            write_snapshot(DATA / STATUS_FILE, snapshot)
        except (OSError, ValueError, TypeError):
            # Diagnostics must never prevent inference or reconnects.
            pass

    def _load_diagnostics(self):
        """Keep a small private local buffer through WSS disconnects/restarts."""
        try:
            if self._diag_path.stat().st_size > 96 * 1024:
                return
            state = json.loads(self._diag_path.read_text(encoding="utf-8"))
            last = state.get("last_seq", 0)
            if type(last) is int and 0 <= last < 2**53:
                self._diag_seq = last
            entries = state.get("pending", [])
            if isinstance(entries, list):
                for item in entries[-120:]:
                    try:
                        safe = validate_diagnostic(item)
                    except ValueError:
                        continue
                    if safe["seq"] <= self._diag_seq:
                        self._diag_pending.append(safe)
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    def _persist_diagnostics(self):
        # Only validated enums, numbers and catalog model IDs are written.
        target = self._diag_path.with_suffix(".tmp")
        try:
            data = json.dumps({"last_seq": self._diag_seq,
                               "pending": self._diag_pending}, separators=(",", ":"))
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(data)
            os.replace(target, self._diag_path)
        except OSError:
            # Diagnostic disk I/O must never make a working inference fail.
            pass

    def _diag(self, kind, code, *, level="info", model=None, metrics=None):
        """Append only a strict, privacy-safe diagnostic entry."""
        self._diag_seq += 1
        entry = {"seq": self._diag_seq, "kind": kind, "code": code,
                 "level": level, "model": model if model in CATALOG else "",
                 "occurred_at": int(time.time()), "metrics": metrics or {}}
        try:
            self._diag_pending.append(validate_diagnostic(entry))
        except ValueError:
            return
        self._diag_pending = self._diag_pending[-120:]
        self._persist_diagnostics()

    def _ack_diag(self, seq):
        if type(seq) is not int:
            return
        remaining = [entry for entry in self._diag_pending if entry["seq"] != seq]
        if len(remaining) != len(self._diag_pending):
            self._diag_pending = remaining
            self._persist_diagnostics()

    async def _send_diagnostics(self, ws):
        """Replay pending structured entries after reconnect, with server ack."""
        sent = set()
        while True:
            pending = [item for item in self._diag_pending if item["seq"] not in sent]
            for item in pending[:16]:
                await self.send(ws, {"type": "diagnostic", **item})
                sent.add(item["seq"])
            await asyncio.sleep(2)

    def _resource_metrics(self, mid):
        # Diagnostics are best effort: a broken model mount must not crash
        # the worker a second time while it is reporting the first error.
        mib = 1024 ** 2
        try:
            return {
                "ram_limit_mib": max(0, memory_limit() // mib),
                "ram_available_mib": max(0, memory_available() // mib),
                "disk_limit_mib": max(0, DISK_LIMIT_BYTES // mib),
                "disk_used_mib": max(0, used_bytes(MODELS) // mib),
                "model_size_mib": max(0, int(CATALOG[mid]["size"]) // mib),
            }
        except (OSError, ValueError, KeyError):
            return {}

    def _activity(self, phase, model=None, kind=None):
        now = time.time()
        if phase in ("idle", "starting", "connecting", "disconnected"):
            self.current_model = None
            self.current_kind = None
            self.job_started_at = None
        else:
            if self.job_started_at is None:
                self.job_started_at = now
            self.current_model = model
            if kind is not None:
                self.current_kind = kind
        old_phase = self.phase
        self.phase = phase
        self.phase_started_at = now
        self._publish_snapshot()
        transitions = {
            "starting": ("lifecycle", "starting"),
            "connecting": ("network", "connecting"),
            "disconnected": ("network", "disconnected"),
            "checking disk / downloading": ("model", "download_start"),
            "loading into RAM": ("model", "load_start"),
            "unloading": ("model", "unload_start"),
            "benchmarking": ("model", "benchmark_start"),
            "command": ("operation", "operation_start"),
            "preparing inference": ("inference", "inference_start"),
        }
        if phase != old_phase and phase in transitions:
            kind, code = transitions[phase]
            self._diag(kind, code, model=model)

    def _read_state(self):
        try:
            state = json.loads(self.state_path.read_text())
            if state.get("fingerprint") != self.fingerprint:
                return
            capabilities = state.get("capabilities", {})
            last_used = state.get("last_used", {})
            if isinstance(capabilities, dict):
                self.capabilities = {k: dict(v) for k, v in capabilities.items()
                                     if k in CATALOG and isinstance(v, dict)
                                     and v.get("status") in ("supported", "unsupported", "error", "testing")}
                for result in self.capabilities.values():
                    if result.get("status") == "testing":
                        result.update(status="error",
                                      reason="Worker stopped during model test (possible resource exhaustion)")
            if isinstance(last_used, dict):
                self.last_used = {k: float(v) for k, v in last_used.items()
                                  if k in CATALOG and isinstance(v, (float, int))}
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    def _save_state(self):
        data = json.dumps({"fingerprint": self.fingerprint,
                           "capabilities": self.capabilities,
                           "last_used": self.last_used})
        tmp = self.state_path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(data)
        os.replace(tmp, self.state_path)

    def _cached_usage(self):
        now = time.monotonic()
        sampled_at, usage = self._usage_cache
        if now - sampled_at >= 10 or not sampled_at:
            usage = used_bytes(MODELS)
            self._usage_cache = (now, usage)
        return usage

    def _network_status(self):
        latency = getattr(self._wss, "latency", None)
        ping_ms = None
        if (self.connected and type(latency) in (float, int)
                and math.isfinite(latency) and latency > 0):
            ping_ms = min(300_000, max(1, round(latency * 1000)))
        return {
            "connected_since": self._connected_since if self.connected else 0,
            "ping_rtt_ms": ping_ms,
            "reconnect_count": min(100_000_000, self._reconnect_count),
            "last_disconnect_at": self._last_disconnect_at,
            "last_disconnect_code": self._last_disconnect_code,
        }

    def _runtime_fingerprint(self, mid):
        item=CATALOG.get(mid)
        return (item["sha256"],item["revision"],item["ctx"],REASONING_MODE) if item else None

    def _model_ready(self,mid):
        if self._runtime is not None:
            fingerprint=self._runtime_fingerprint(mid)
            return fingerprint is not None and self._runtime.get(mid,fingerprint) is not None
        return bool(self.active==mid and self.process and self.process.returncode is None)

    def _sync_runtime(self,mid=None):
        if self._runtime is None:
            return
        selected=self._runtime.get(mid,self._runtime_fingerprint(mid)) if mid and self._model_ready(mid) else None
        if selected is None and self.active and self._model_ready(self.active):
            selected=self._runtime.get(self.active,self._runtime_fingerprint(self.active))
        if selected is None:
            selected=max((r for r in self._runtime.loaded() if self._model_ready(r.model)),
                         key=lambda r:r.last_used,default=None)
        self.active=selected.model if selected else None
        self.process=selected.process if selected else None
        self.last_load_seconds=selected.load_seconds if selected else None

    def _backend_port(self,mid):
        if self._runtime is None:
            return PORT
        runtime=self._runtime.get(mid,self._runtime_fingerprint(mid))
        if runtime is None:
            raise RuntimeError("Runtime is not ready")
        return runtime.port

    def _runtime_status(self):
        if self._runtime is None:
            return {"runtime_protocol":0,"max_loaded_models":1,
                    "loaded_models":[{"model":self.active,"ready":True}]
                    if self.active and self._model_ready(self.active) else []}
        # Only approved, version-matched models may be advertised as ready.
        rows=[]
        for row in self._runtime.snapshot():
            mid=row["model"]
            if not self._model_ready(mid) or (self.policy is not None and mid not in self.policy):
                continue
            pid=getattr(self._runtime.get(mid).process,"pid",None)
            if type(pid) is int and pid>0:
                proc=llama_server_process(pid=pid)
                if proc is not None:
                    row["rss_bytes"]=proc["rss_bytes"]
            rows.append(row)
        return {"runtime_protocol":int(self._runtime_negotiated),
                "max_loaded_models":self.max_loaded_models,
                "loaded_models":rows,
                "runtime_counts":{"loads":self._runtime.loads,"hits":self._runtime.hits,
                                  "evictions":self._runtime.evictions}}

    def _ram_admission(self):
        if self._runtime is None:
            return {}
        protected=set(self._slots.protected_models) if self._slots is not None else set()
        for cmd in (self._prefetch_active,self._prefetch_next):
            if cmd is not None:
                protected.add(cmd["model"])
        available,limit,used=memory_available(),memory_limit(),cgroup_memory_used()
        return {mid:self._runtime.admission_plan(
                    mid,self._runtime_fingerprint(mid),model_ram_requirement(model["size"]),
                    model["ctx"]>4096,protected,available=available,limit=limit,used=used)
                for mid,model in CATALOG.items()
                if (self.policy is None or mid in self.policy)
                and self.capabilities.get(mid,{}).get("status")=="supported"
                and model_file(mid).exists()}

    def status(self):
        self._sync_runtime()
        ready = bool(self.active and self._model_ready(self.active))
        status = {"installed": [k for k in CATALOG if model_file(k).exists()],
                "active": self.active if ready else None, "ready": ready,
                "capabilities": self.capabilities,
                "busy": self.lock.locked() or bool(self.tasks) or self._prefetch_active is not None or self._parallel_busy(),
                "running_tasks": max(int(self.lock.locked()),len(self._slots.active) if self._slots else 0),
                "prefetch_protocol": 1 if self._prefetch_enabled else 0,
                "prefetch_pending": int(self._prefetch_next is not None or
                                        (self._slots is not None and self._slots.pending is not None)),
                "disk_used_bytes": self._cached_usage(),
                "disk_limit_bytes": DISK_LIMIT_BYTES,
                "policy_revision": self.policy_revision,
                **self._runtime_status(),
                "network": self._network_status()}
        if self._reliability_negotiated:
            status["ram_admission"]=self._ram_admission()
            details=memory_details()
            if self._runtime is not None:
                entries=list(self._runtime.entries.values())
                details["reserved_bytes"]=sum(r.reserved_bytes for r in entries)
                details["resident_file_bytes"]=sum(r.file_bytes for r in entries)
                details["safety_margin_bytes"]=max(memory_safety_margin(),memory_limit()//10)
            status["memory_accounting"]=details
            status["maintenance_busy"]=bool(self.lock.locked() and not self.tasks
                and self._prefetch_active is None and not self._parallel_busy())
        if self._slots is not None:
            headroom=self._parallel_headroom()
            status["concurrent_slots"]=(self._slots.maximum if headroom is not None
                and headroom >= 2*self._parallel_extra_bytes() and not self._parallel_broken
                and (not self._auto_concurrency or self._calibrated_models()) else 1)
            status["concurrent_max"]=self._slots.maximum
            status["concurrent_active"]=len(self._slots.active)
            status["concurrent_ready_models"]=sorted(self._parallel_ready_models())
            status["concurrent_active_models"]=sorted(r.model for r in self._slots.active.values())
            if self._auto_concurrency:
                status["calibrated_models"]=sorted(self._calibrated_models())
        host_updater = read_host_updater_status()
        if host_updater is not None:
            status["host_updater"] = host_updater
        return status

    async def credentials(self):
        if IDENTITY.exists():
            identity = json.loads(IDENTITY.read_text())
            if identity.get("node_id") and identity.get("node_secret"):
                return identity
        if not TOKEN:
            raise RuntimeError("Missing one-time enrollment token")
        async with httpx.AsyncClient(timeout=20) as client:
            res = await client.post(PROXY + "/compute/enroll", json={"token": TOKEN, "name": NAME})
            res.raise_for_status()
            identity = res.json()
        tmp = IDENTITY.with_suffix(".tmp")
        tmp.write_text(json.dumps(identity))
        os.chmod(tmp, 0o600)
        os.replace(tmp, IDENTITY)
        return identity

    async def send(self, ws, msg):
        async with self.write_lock:
            await ws.send(json.dumps(msg, separators=(",", ":")))

    def _pending_update_probe(self):
        """Read a local host-updater request; never accept arbitrary commands."""
        request = DATA / "update-probe-request.json"
        result = DATA / "update-probe-result.json"
        try:
            if request.stat().st_size > 1024:
                return None
            value = json.loads(request.read_text())
            if not isinstance(value, dict):
                return None
            ident, mid, expiry = value.get("id"), value.get("model"), value.get("expires_at")
            now = int(time.time())
            if (not isinstance(ident, str) or not re.fullmatch(r"[0-9a-f]{32}", ident)
                    or not isinstance(mid, str) or mid not in CATALOG
                    or type(expiry) is not int or not now <= expiry <= now + 900):
                return None
            if result.is_file() and result.stat().st_size <= 1024:
                old = json.loads(result.read_text())
                if isinstance(old, dict) and old.get("id") == ident:
                    return None
            return {"id": ident, "model": mid, "expires_at": expiry}
        except (OSError, ValueError, TypeError):
            return None

    async def _run_update_probe(self, ws, probe):
        """One real bounded model benchmark after host-managed image replacement.

        A known-working model is supplied by the local host updater. A resource
        or ambiguous failure must not be reported as a confirmed regression.
        """
        mid = probe["model"]
        async with self.lock:
            if self.tasks or self._prefetch_active is not None or self._parallel_busy():
                return
            status, reason = "inconclusive", "policy_rejected"
            if mid in (self.policy or []) and model_file(mid).is_file():
                self._last_backend_exit.pop(mid, None)
                self._last_backend_error.pop(mid, None)
                try:
                    state = await self.test_model(mid)
                    exit_code = self._last_backend_exit.get(mid)
                    backend_code = self._last_backend_error.get(mid)
                    if state.get("status") == "supported":
                        status, reason = "passed", "test_supported"
                    elif exit_code == "backend_cgroup_oom_kill_observed" or backend_code == "backend_out_of_memory":
                        reason = "backend_out_of_memory"
                    elif exit_code in {"backend_illegal_instruction", "backend_segmentation_fault"}:
                        status, reason = "failed", exit_code
                    elif backend_code in {"backend_unsupported", "backend_chat_template_error"}:
                        status, reason = "failed", backend_code
                    else:
                        reason = error_code(state.get("reason", ""))
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    reason = error_code(exc)
                finally:
                    self._activity("idle")
            try:
                write_snapshot(DATA / "update-probe-result.json",
                               {"schema": 1, "id": probe["id"], "status": status, "reason": reason})
            except (OSError, ValueError):
                pass
        await self.telemetry(ws)

    async def heartbeat(self, ws):
        """15-second network heartbeat, 1-second local diagnostics snapshot.

        Keep local TUI responsive without multiplying WSS telemetry traffic.
        """
        while True:
            await self.send(ws, {"type": "telemetry", "hardware": hardware(), "models": self.status()})
            if (self.policy is not None and not self.tasks and self._prefetch_active is None
                    and not self._parallel_busy()
                    and (self.reconcile_task is None or self.reconcile_task.done())):
                probe = self._pending_update_probe()
                if probe is not None:
                    self.reconcile_task = asyncio.create_task(self._run_update_probe(ws, probe))
                elif self._reconcile_pending or any(self._should_test(mid) for mid in self.policy):
                    self.reconcile_task = asyncio.create_task(self.reconcile(ws))
            for _ in range(15):
                self._publish_snapshot()
                await asyncio.sleep(1)

    async def _live_runtime(self, ws):
        """Best-effort, bounded runtime samples. No SQLite or routing state changes."""
        previous_cpu = previous_llama = previous_tokens = None
        previous_job = None
        async with httpx.AsyncClient(timeout=0.5, trust_env=False) as client:
            while True:
                started = time.monotonic()
                try:
                    phase = self.phase
                    job = self.job_started_at
                    cpus = cpu_count()
                    usage = cgroup_cpu_usage()
                    container_cpu = (cpu_percent(previous_cpu, (usage, started), cpus)
                                     if usage is not None else None)
                    previous_cpu = (usage, started) if usage is not None else None
                    proc = (llama_server_process(pid=getattr(self.process,"pid",None))
                            if self._runtime is not None and self.process is not None
                            else llama_server_process() if self._runtime is None else None)
                    inference_cpu = None
                    if proc is not None:
                        if previous_llama and previous_llama[0] == proc["pid"]:
                            inference_cpu = cpu_percent(
                                (previous_llama[1], previous_llama[2]),
                                (proc["cpu_usec"], started), cpus)
                        previous_llama = (proc["pid"], proc["cpu_usec"], started)
                    else:
                        previous_llama = None
                    decoded = tps = None
                    job_key = (job, proc["pid"] if proc else None)
                    if phase != "generating" or job_key != previous_job:
                        previous_tokens = None
                    previous_job = job_key
                    if phase == "generating" and proc is not None:
                        try:
                            result = await client.get(f"http://127.0.0.1:{self._backend_port(self.active)}/slots")
                            if result.status_code == 200 and len(result.content) <= 1024 * 1024:
                                counter = active_slot_counter(result.json())
                                if counter is not None and self.phase == phase and self.job_started_at == job:
                                    current = (*counter, time.monotonic())
                                    decoded = counter[1]
                                    tps = token_rate(previous_tokens, current)
                                    previous_tokens = current
                                else:
                                    previous_tokens = None
                            else:
                                previous_tokens = None
                        except (httpx.HTTPError, ValueError, TypeError):
                            previous_tokens = None
                    if self.phase != phase or self.job_started_at != job:
                        decoded = tps = None
                        previous_tokens = None
                    # Only numeric measurements and controlled phase/model metadata
                    # leave the container. No slot JSON, prompts or output text.
                    sample = {
                        "phase": self.phase, "model": self.current_model,
                        "loaded_model": (self.active if self.process and self.process.returncode is None else None),
                        "kind": self.current_kind,
                        "elapsed_seconds": max(0, int(time.time() - (self.job_started_at or self.phase_started_at))),
                        "cpu": inference_cpu, "container_cpu": container_cpu,
                        "ram_used": cgroup_memory_used(), "ram_limit": memory_limit(),
                        "llama_rss": proc["rss_bytes"] if proc else None,
                        "generation_tps": tps, "decoded_tokens": decoded,
                    }
                    await self.send(ws, {"type": "runtime", "sample": sample})
                except Exception:
                    # Runtime diagnostics must never terminate inference or
                    # force a reconnect. The normal heartbeat owns connection health.
                    previous_cpu = previous_llama = previous_tokens = None
                await asyncio.sleep(max(0.1, 1.0 - (time.monotonic() - started)))

    async def telemetry(self, ws):
        try:
            await self.send(ws, {"type": "telemetry", "hardware": hardware(),
                                 "models": self.status()})
        except Exception:
            # Reconciliation is also able to finish when WSS reconnects.
            pass

    def _should_test(self, mid, *, force=False):
        previous = self.capabilities.get(mid)
        # Reclaimable memory from existing runtimes is deliberately not
        # assumed here: a retry must not churn healthy resident models.
        # Avoid repeated /proc reads for healthy models or permanent failures.
        available = required = None
        if isinstance(previous, dict) and previous.get("failure_reason_code") == "ram_available":
            available = memory_available()
            required = model_ram_requirement(int(CATALOG[mid]["size"])) + memory_safety_margin()
        return should_test_model(previous, force=force, available=available,
                                 required=required, backend_revision=BACKEND_REVISION)

    def mark_model(self, mid, status, reason="", seconds=0, benchmark=None):
        previous = self.capabilities.get(mid, {})
        failures = previous.get("failure_count", 0)
        if type(failures) is not int:
            failures = 0
        # The intermediate "testing" state must preserve the backoff history.
        # Successful tests clear it. Unsupported models already have no retry.
        failures = max(0, min(MAX_MODEL_FAILURE_COUNT, failures))
        if status == "error":
            failures = min(MAX_MODEL_FAILURE_COUNT, failures + 1)
        elif status in ("supported", "unsupported"):
            failures = 0
        failure_code = error_code(reason)
        if status == "error" and failure_code == "llama_crashed":
            observed = self._last_backend_exit.get(mid)
            if observed == "backend_illegal_instruction":
                failure_code = observed
                reason = "backend_illegal_instruction"
        self.capabilities[mid] = {
            "failure_count": failures,
            "status": status, "reason": str(reason)[:240],
            "test_seconds": round(float(seconds), 2),
            "tested_at": int(time.time()),
        }
        if status == "error":
            self.capabilities[mid]["failure_reason_code"] = failure_code
            self.capabilities[mid]["failure_revision"] = BACKEND_REVISION
            if failure_code == "ram_available":
                self.capabilities[mid]["failed_available_bytes"] = memory_available()
        if isinstance(benchmark, dict):
            self.capabilities[mid]["benchmark"] = benchmark
        self._save_state()
        self._publish_snapshot()
        if status == "testing":
            code, level = "test_start", "info"
        elif status == "supported":
            code, level = "test_supported", "info"
        elif status == "unsupported":
            code, level = error_code(reason), "warning"
            if code == "unknown_error":
                code = "test_unsupported"
        else:
            code, level = failure_code, "error"
            if code == "unknown_error":
                code = "test_failed"
        self._diag("model_test", code, level=level, model=mid,
                   metrics=self._resource_metrics(mid)
                   if status in ("unsupported", "error") else {}) 

    async def ensure_installed(self, mid):
        self._activity("checking disk / downloading", mid)
        if self._runtime is not None and mid in self._runtime.entries:
            if self._runtime.entries[mid].fingerprint!=self._runtime_fingerprint(mid):
                await self.unload(mid)
        protected = (set(self._runtime.entries) if self._runtime is not None
                     else {self.active} if self.active else set())
        if self._prefetch_next:
            protected.add(self._prefetch_next["model"])
        if self._slots is not None:
            protected.update(self._slots.protected_models)
        # A to_thread download cannot be cancelled by cancelling its await.
        # Wait for the bounded disk operation before releasing the worker lock.
        if self._runtime is not None:
            from worker.runtime_manager import finish_cleanup
            evicted = await finish_cleanup(asyncio.to_thread(download,mid,self.last_used,protected))
        else:
            evicted = await asyncio.to_thread(download, mid, self.last_used, protected)
        self.last_used[mid] = time.time()
        self._save_state()
        return evicted

    async def benchmark(self, mid):
        """One real non-thinking completion to prove the CPU backend works."""
        self._activity("benchmarking", mid, "self-test")
        async with httpx.AsyncClient(timeout=180) as client:
            started = time.monotonic()
            response = await client.post(
                f"http://127.0.0.1:{self._backend_port(mid)}/v1/chat/completions",
                json={"model": mid, "stream": False, "max_tokens": 64,
                      "chat_template_kwargs": {"enable_thinking": False},
                      "messages": [{"role": "user",
                                    "content": "Reply with exactly: READY"}]},
            )
            response.raise_for_status()
            data = response.json()
            choices = data.get("choices", [])
            content = choices[0].get("message", {}).get("content") if choices else None
            if not isinstance(content, str) or not content.strip():
                raise RuntimeError("Inference returned no visible answer")
            result = benchmark_metrics(data, time.monotonic() - started)
            # The READY probe may generate only two tokens. A second bounded,
            # non-thinking probe provides a more representative throughput
            # sample without making valid models depend on this optional test.
            try:
                started = time.monotonic()
                perf = await client.post(
                    f"http://127.0.0.1:{self._backend_port(mid)}/v1/chat/completions",
                    json={"model": mid, "stream": False, "max_tokens": 64,
                          "chat_template_kwargs": {"enable_thinking": False},
                          "messages": [{"role": "user", "content":
                                        "Count from 1 to 40, comma separated, no explanation."}]},
                )
                perf.raise_for_status()
                measured = benchmark_metrics(perf.json(), time.monotonic() - started)
                for field in ("prompt_tps", "generation_tps", "wall_seconds"):
                    if field in measured:
                        result[field] = measured[field]
            except (httpx.HTTPError, ValueError, KeyError):
                pass  # Never fail model support merely for a speed probe.
            if self.last_load_seconds is not None:
                result["load_seconds"] = round(max(0, float(self.last_load_seconds)), 3)
            return result

    async def receive_policy(self, ws, message):
        selected = message.get("models")
        version = message.get("revision")
        if (type(version) is not int or version < 1 or not isinstance(selected, list)
                or len(set(str(x) for x in selected)) != len(selected)):
            return
        try:
            async with self.lock:
                catalog_changed = self._apply_remote_catalog(message.get("catalog"))
        except (ValueError, OSError, TypeError):
            # Never allow an unpinned or malformed remote download target.
            return
        if (len(selected) > len(CATALOG)
                or any(not isinstance(x, str) or x not in CATALOG for x in selected)):
            return
        previous = self.policy
        old_version = self.policy_revision
        self.policy = selected
        self.policy_revision = version
        self._diag("policy", "policy_received")
        self._publish_snapshot()
        if previous != selected:
            # A node may get a new model assignment at the same global revision.
            self.policy_generation += 1
        # Re-saving an unchanged policy deliberately re-tests; merely
        # inspecting/adding a disabled catalog entry must not re-run expensive
        # benchmarks for every already verified model.
        self.force_retest = (not catalog_changed and previous == selected
                             and old_version not in (0, version))
        if self.reconcile_task is None or self.reconcile_task.done():
            if self._runtime is not None and (self.tasks or self._prefetch_active is not None or self._parallel_busy()):
                self._reconcile_pending=True
            else:
                self.reconcile_task = asyncio.create_task(self.reconcile(ws))

    async def test_model(self, mid):
        """Perform actual CPU load and inference, with caller holding self.lock."""
        if mid not in CATALOG:
            raise ValueError("Model not in approved catalog")
        started = time.monotonic()
        self._last_backend_exit.pop(mid, None)
        self._last_backend_error.pop(mid, None)
        self.mark_model(mid, "testing")
        model = CATALOG[mid]
        max_file = max(model["size"] + 16 * 1024**2, int(model["size"] * 1.15))
        required_ram = model_ram_requirement(int(model["size"]))
        if max_file > DISK_LIMIT_BYTES:
            self.mark_model(mid, "unsupported", "Exceeds configured model disk limit")
        elif required_ram + memory_safety_margin() > memory_limit():
            self.mark_model(mid, "unsupported",
                            "Model plus runtime safety margin exceeds configured cgroup RAM")
        else:
            try:
                if self._runtime is None:
                    await self.unload()
                await self.ensure_installed(mid)
                await self.load(mid)
                measured = await self.benchmark(mid)
                if self._runtime is None:
                    await self.unload()
                self.mark_model(mid, "supported", "Actual inference passed",
                                time.monotonic() - started, benchmark=measured)
            except asyncio.CancelledError:
                if self._runtime is not None:
                    await self.unload(mid)
                raise
            except Exception as exc:
                if self._runtime is not None:
                    await self.unload(mid)
                else:
                    await self.unload()
                self.mark_model(mid, "error", str(exc),
                                time.monotonic() - started)
        return self.capabilities[mid]

    async def reconcile(self, ws):
        """Test requested models, report capacity, and warm the preferred one.

        All destructive model-store operations are serialized against inference.
        The configured disk cap is enforced even if the policy selects more
        models than can be cached simultaneously.
        """
        while self.policy is not None:
            self._reconcile_pending=False
            selected = list(self.policy)
            version = self.policy_revision
            generation = self.policy_generation
            if self._runtime is not None:
                async with self.lock:
                    if self.tasks or self._prefetch_active is not None or self._parallel_busy():
                        self._reconcile_pending=True
                        return
                    if version != self.policy_revision or generation != self.policy_generation:
                        continue
                    await self._runtime.prune(set(selected),
                        {mid:self._runtime_fingerprint(mid) for mid in selected})
                    self._sync_runtime()
            retest = getattr(self, "force_retest", False)
            self.force_retest = False
            # Test from lowest priority first so the preferred model is cached
            # last and remains available on small volumes.
            for mid in reversed(selected):
                if version != self.policy_revision or generation != self.policy_generation:
                    break
                if not self._should_test(mid, force=retest):
                    continue
                async with self.lock:
                    if self._runtime is not None and (self.tasks or self._prefetch_active is not None or self._parallel_busy()):
                        self._reconcile_pending=True
                        self.force_retest=retest
                        return
                    await self.test_model(mid)
                await self.telemetry(ws)
            if version != self.policy_revision or generation != self.policy_generation:
                continue
            preferred = next((mid for mid in selected
                              if self.capabilities.get(mid, {}).get("status") == "supported"),
                             None)
            try:
                async with self.lock:
                    if self._runtime is not None and (self.tasks or self._prefetch_active is not None or self._parallel_busy()):
                        self._reconcile_pending=True
                        return
                    if version != self.policy_revision or generation != self.policy_generation:
                        continue
                    if preferred is None:
                        await self.unload()
                    elif not self._model_ready(preferred):
                        if self._runtime is None:
                            await self.unload()
                        await self.ensure_installed(preferred)
                        await self.load(preferred)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if preferred:
                    self.mark_model(preferred, "error", "Warmup: " + str(exc))
            await self.telemetry(ws)
            self._activity("idle")
            if version == self.policy_revision and generation == self.policy_generation:
                break

    def _report_backend_exit(self, mid, returncode, oom_before):
        """Report startup failure evidence before process cleanup loses it."""
        code, metrics = backend_exit_diagnostic(
            returncode, oom_before, cgroup_oom_kills())
        self._last_backend_exit[mid] = code
        metrics.update(cgroup_memory_metrics())
        metrics.update(self._resource_metrics(mid))
        self._diag("model", code, level="error", model=mid, metrics=metrics)

    async def _capture_backend_errors(self, proc, mid):
        """Observe only known llama.cpp stderr failure signatures.

        NEVER forward or persist raw stderr; upstream versions may include
        user-provided prompt text and even model responses in their logs.
        """
        seen = set()
        try:
            while proc.stderr is not None:
                line = await proc.stderr.readline()
                if not line:
                    break
                code = backend_error_code(line)
                if code and code not in seen:
                    seen.add(code)
                    # Preserve OOM evidence if subsequent backend cleanup
                    # emits a more generic failure message.
                    if self._last_backend_error.get(mid) != "backend_out_of_memory":
                        self._last_backend_error[mid] = code
                    self._diag("model", code, level="error", model=mid)
        except (OSError, ValueError, asyncio.LimitOverrunError):
            # Capturing stderr is optional diagnostics, not a failure of the
            # inference service. Ignore malformed or oversized backend lines.
            pass

    async def unload(self, mid=None):
        if self._runtime is not None:
            if mid is None:
                await self._runtime.close()
            else:
                await self._runtime.unload(mid)
            self._sync_runtime()
            return
        if mid is not None and self.active != mid:
            return
        if self.process and self.process.returncode is None:
            self._activity("unloading", self.active)
            self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), 15)
            except asyncio.TimeoutError:
                self.process.kill()
                await self.process.wait()
        if self.backend_log_task is not None:
            self.backend_log_task.cancel()
            await asyncio.gather(self.backend_log_task, return_exceptions=True)
            self.backend_log_task = None
        self.process, self.active = None, None

    async def _load_multi(self,mid,path,*,speculative=False):
        fingerprint=self._runtime_fingerprint(mid)
        if fingerprint is None:
            raise RuntimeError("Model not approved")
        size=path.stat().st_size
        required=model_ram_requirement(size)
        # Nonstandard large contexts are isolated until their peak RAM has
        # been measured. A conservative estimate is not a hard memory cap.
        exclusive=CATALOG[mid]["ctx"]>4096
        if not self._model_ready(mid):
            self._activity("loading into RAM",mid)

        oom_before = None

        async def spawn(port):
            nonlocal oom_before
            oom_before = cgroup_oom_kills()
            self._last_backend_exit.pop(mid, None)
            self._last_backend_error.pop(mid, None)
            return await asyncio.create_subprocess_exec(
                "/usr/local/bin/llama-server","-m",str(path),"--alias",mid,
                "--host","127.0.0.1","--port",str(port),
                "-t",str(self._inference_threads),
                "-tb",str(self._inference_threads),
                "-c",str(CATALOG[mid]["ctx"]),"-np","1","-ngl","0",
                *model_batch_args(memory_limit()),
                "--no-webui","--no-mmproj","--jinja","--reasoning",REASONING_MODE,
                stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.PIPE)

        async def health(runtime):
            async with httpx.AsyncClient(timeout=10,trust_env=False) as client:
                for _ in range(180):
                    if not runtime.alive:
                        self._report_backend_exit(
                            mid, getattr(runtime.process, "returncode", None), oom_before)
                        raise RuntimeError("llama-server crashed during startup")
                    try:
                        result=await client.get(f"http://127.0.0.1:{runtime.port}/health")
                        if result.status_code==200:
                            return
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(2)
            raise RuntimeError("llama-server did not become ready")

        protected={self._prefetch_next["model"]} if self._prefetch_next else set()
        if self._slots is not None:
            protected.update(self._slots.protected_models)
        try:
            await self._runtime.load(mid,fingerprint,size,required,exclusive,spawn,health,
                                     self._capture_backend_errors,protected,evict=not speculative)
        finally:
            self._sync_runtime(mid)
            self._publish_snapshot()

    async def load(self, mid):
        path = model_file(mid)
        if not path.exists():
            raise RuntimeError("Model not installed")
        if self._runtime is not None:
            await self._load_multi(mid,path)
            return
        if self.active == mid and self.status()["ready"]:
            return
        required = model_ram_requirement(path.stat().st_size)
        if required + memory_safety_margin() > memory_limit():
            raise RuntimeError("Model exceeds cgroup RAM limit with required safety margin")
        # Page cache from SHA256/model download is reclaimable. Do not include
        # it as resident used memory when considering model startup.
        available = memory_available()
        if required + memory_safety_margin() > available:
            raise RuntimeError(
                f"Insufficient *reclaimable-adjusted* available memory: "
                f"need {required // 1024**2} MiB, have {available // 1024**2} MiB"
            )
        await self.unload()
        self._activity("loading into RAM", mid)
        started_loading = time.monotonic()
        oom_before = cgroup_oom_kills()
        self._last_backend_exit.pop(mid, None)
        self._last_backend_error.pop(mid, None)
        self.process = await asyncio.create_subprocess_exec(
            "/usr/local/bin/llama-server", "-m", str(path), "--alias", mid,
            "--host", "127.0.0.1", "--port", str(PORT),
            "-t", str(min(int(os.getenv("WORKER_THREADS", "4")), cpu_count())),
            "-c", str(CATALOG[mid]["ctx"]), "-np", "1", "-ngl", "0",
            *model_batch_args(memory_limit()),
            "--no-webui", "--no-mmproj", "--jinja", "--reasoning", REASONING_MODE,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        self.backend_log_task = asyncio.create_task(
            self._capture_backend_errors(self.process, mid))
        self.active = mid
        async with httpx.AsyncClient(timeout=10) as client:
            for _ in range(180):
                if self.process.returncode is not None:
                    self._report_backend_exit(mid, self.process.returncode, oom_before)
                    await self.unload()
                    raise RuntimeError("llama-server crashed during startup")
                try:
                    result = await client.get(f"http://127.0.0.1:{PORT}/health")
                    if result.status_code == 200:
                        self.last_load_seconds = time.monotonic() - started_loading
                        self._publish_snapshot()
                        return
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(2)
        await self.unload()
        raise RuntimeError("llama-server did not become ready")

    async def command(self, ws, msg):
        cid, mid, action = msg["id"], msg.get("model"), msg.get("action")
        report=None
        try:
            if mid not in CATALOG:
                raise ValueError("Unapproved model")
            async with self.lock:
                self._activity("command", mid, action)
                if action == "install":
                    await self.ensure_installed(mid)
                elif action == "test":
                    previous_active = self.active if self.status()["ready"] else None
                    try:
                        result = await self.test_model(mid)
                    finally:
                        # Preserve normal serving behavior after an explicit
                        # admin benchmark, including failed experiments.
                        if self._runtime is None and previous_active and previous_active in CATALOG:
                            try:
                                await self.ensure_installed(previous_active)
                                await self.load(previous_active)
                            except Exception as exc:
                                self.mark_model(previous_active, "error",
                                                "Restore after test: " + str(exc))
                    if result["status"] != "supported":
                        raise RuntimeError(result.get("reason") or "Model failed CPU self-test")
                elif action == "calibrate_concurrency":
                    report=await self._calibrate_concurrency(msg)
                elif action == "smart_preload":
                    if (not self._runtime_negotiated or self._runtime is None
                            or self.policy is None or mid not in self.policy
                            or CATALOG[mid]["ctx"] > 4096
                            or self.capabilities.get(mid, {}).get("status") != "supported"):
                        raise RuntimeError("Model not eligible for smart preload")
                    path = model_file(mid)
                    if not path.is_file():
                        raise RuntimeError("Smart preload requires an installed model")
                    seconds = msg.get("timeout_seconds")
                    if type(seconds) is not int or not 1 <= seconds <= 15:
                        raise RuntimeError("Invalid smart preload deadline")
                    async with asyncio.timeout(seconds):
                        await asyncio.to_thread(verify_model, path, CATALOG[mid]["sha256"],
                                                deadline=time.monotonic() + seconds)
                        await self._load_multi(mid,path,speculative=True)
                elif action == "load":
                    # Never evict the currently working models to download a
                    # GGUF that cannot fit the configured container RAM cap.
                    required = model_ram_requirement(int(CATALOG[mid]["size"])) + memory_safety_margin()
                    if required > memory_limit():
                        raise RuntimeError(
                            f"Cannot load {mid}: estimated {required // 1024**2} MiB "
                            f"exceeds worker RAM limit {memory_limit() // 1024**2} MiB. "
                            "Increase Docker mem_limit or choose a smaller model."
                        )
                    if self._runtime is None:
                        await self.unload()
                    await self.ensure_installed(mid)
                    await self.load(mid)
                elif action == "unload":
                    if self._runtime is None:
                        await self.unload()
                    else:
                        await self.unload(mid)
                elif action == "delete":
                    if self._runtime is not None:
                        await self.unload(mid)
                    elif mid == self.active:
                        await self.unload()
                    remove_model(MODELS, mid)
                    self.last_used.pop(mid, None)
                    self._save_state()
                else:
                    raise ValueError("Invalid action")
            self._diag("operation", "operation_succeeded", model=mid)
            await self.send(ws, {"type": "result", "id": cid, "ok": True,
                                 **({"calibration":report} if report is not None else {})})
            await self.send(ws, {"type": "telemetry", "hardware": hardware(), "models": self.status()})
        except Exception as exc:
            self._diag("operation", error_code(exc)
                       if error_code(exc) != "unknown_error" else "operation_failed",
                       level="error", model=mid)
            await self.send(ws, {"type": "error", "id": cid, "error": str(exc)[:400]})
        finally:
            self.tasks.pop(cid, None)
            self._activity("idle")

    async def _report_phases(self,ws,cid,phases):
        if self._reliability_negotiated and phases:
            await self.send(ws,{"type":"phase","id":cid,"metrics":phases})

    async def inference(self, ws, msg):
        cid, mid = msg["id"], msg.get("model")
        phases={}
        preparation=None
        backend_started=None
        try:
            if mid not in CATALOG:
                raise RuntimeError("Model not approved")
            if self.policy is not None and mid not in self.policy:
                raise RuntimeError("Model not enabled in proxy policy")
            payload = msg.get("payload")
            if not isinstance(payload, dict) or len(json.dumps(payload)) > 256 * 1024:
                raise ValueError("Invalid inference payload")
            payload = {**payload, "model": mid}
            async with self.lock:
                # A queued envelope may outlive a policy change. Check again
                # at the actual execution boundary, not just at admission.
                if mid not in CATALOG or (self.policy is not None and mid not in self.policy):
                    raise RuntimeError("Model disabled before inference")
                if msg.get("_prefetch_warm_required") and not self._model_ready(mid):
                    raise RuntimeError("Prefetched runtime is no longer ready")
                if self._prefetch_enabled:
                    deadline = msg.get("_queue_deadline")
                    if deadline is not None and time.monotonic() >= deadline:
                        raise RuntimeError("Prefetch deadline expired")
                    await self.send(ws, {"type":"started","id":cid})
                self._activity("preparing inference", mid, "inference")
                preparation=time.monotonic()
                if not self._model_ready(mid):
                    if self.policy is not None and self.capabilities.get(mid, {}).get("status") != "supported":
                        raise RuntimeError("Model has not passed worker self-test")
                    if self._runtime is None:
                        await self.unload()
                    t=time.monotonic()
                    try:
                        await self.ensure_installed(mid)
                    finally:
                        phases["storage_ms"]=(time.monotonic()-t)*1000
                    t=time.monotonic()
                    try:
                        await self.load(mid)
                    finally:
                        phases["load_ms"]=(time.monotonic()-t)*1000
                    await self.telemetry(ws)
                elif self._runtime is not None:
                    # Reuse updates recency and the compatibility active view.
                    await self.load(mid)
                    phases["storage_ms"]=0.
                    phases["load_ms"]=0.
                phases["prepare_ms"]=(time.monotonic()-preparation)*1000
                await self._report_phases(ws,cid,phases)
                self.last_used[mid] = time.time()
                self._save_state()
                self._activity("generating", mid, "inference")
                backend_started=time.monotonic()
                try:
                    await self._inference_stream(ws, cid, mid, payload)
                except BaseException:
                    if self._runtime is not None:
                        await self.unload(mid)
                    raise
                self._diag("inference", "inference_end", model=mid)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._diag("inference", "inference_failed", level="error", model=mid)
            code=self._inference_error_code(exc, "backend" if backend_started is not None else "prepare")
            if preparation is not None and "prepare_ms" not in phases:
                phases["prepare_ms"]=(time.monotonic()-preparation)*1000
            if backend_started is not None:
                phases["backend_ms"]=(time.monotonic()-backend_started)*1000
            self._diag("inference", code, level="error", model=mid)
            if self._prefetch_enabled:
                self._prefetch_terminal=True
            await self._report_phases(ws,cid,phases)
            await self._reject_run(ws,cid,code,"Inference failed: "+code)
        finally:
            self.tasks.pop(cid, None)
            self._activity("idle")
            # Immediately release the stale busy flag instead of waiting up to
            # the next 15-second heartbeat before the scheduler scores us.
            await self.telemetry(ws)

    @staticmethod
    def _inference_error_code(exc,stage):
        if isinstance(exc,httpx.TimeoutException):
            return "backend_timeout" if stage=="backend" else "timeout"
        if isinstance(exc,httpx.TransportError):
            return "backend_transport_error" if stage=="backend" else "transport_error"
        code=error_code(exc)
        if code!="unknown_error":
            return code
        return "backend_internal_error" if stage=="backend" else "prepare_failed"

    async def _inference_stream(self, ws, cid, mid, payload, *, send_end=True):
            backend_started=time.monotonic()
            async with httpx.AsyncClient(timeout=httpx.Timeout(3600, connect=10)) as client:
                async with client.stream(
                    "POST", f"http://127.0.0.1:{self._backend_port(mid)}/v1/chat/completions", json=payload
                ) as res:
                    if res.status_code != 200:
                        # Response bodies can contain the user prompt. Never
                        # relay them in a diagnostic/error message.
                        raise RuntimeError(f"llama.cpp HTTP {res.status_code}")
                    # Do not request a fixed 32 KiB read: HTTPX would wait
                    # for that much output (or EOF), defeating token-by-token SSE.
                    # Bound each WSS message without buffering tiny SSE frames.
                    async for part in res.aiter_bytes():
                        for offset in range(0, len(part), 32768):
                            piece = part[offset:offset + 32768]
                            await self.send(ws, {"type": "chunk", "id": cid,
                                                 "body": base64.b64encode(piece).decode()})
            await self._report_phases(ws,cid,{"backend_ms":(time.monotonic()-backend_started)*1000})
            if send_end:
                if self._prefetch_enabled:
                    self._prefetch_terminal=True
                await self.send(ws, {"type": "end", "id": cid, "status": 200})

    def _parallel_busy(self):
        return bool(self._slots and (self._slots.active or self._slots.pending is not None))

    @staticmethod
    def _parallel_extra_bytes():
        # Additional conservative buffer above the full resident model
        # estimate. This is a gate, not a measured per-context peak.
        return 512 * 1024**2

    def _parallel_headroom(self):
        if self._runtime is None or cgroup_memory_used() is None:
            return None
        residents=list(self._runtime.entries.values())
        margin=max(memory_safety_margin(),memory_limit()//10)
        return max(0,min(memory_limit()-sum(r.reserved_bytes for r in residents),
                         memory_available()-sum(r.file_bytes for r in residents))-margin)

    def _parallel_ready_models(self):
        return {mid for mid in CATALOG if CATALOG[mid]["ctx"]<=4096
                and (self.policy is None or mid in self.policy)
                and self._model_ready(mid)}

    def _calibrated_models(self):
        if (not self._auto_concurrency or self._calibration is None
                or time.monotonic()>=self._calibration_until
                or not self._calibration.get("approved")):
            return set()
        pair=self._calibration["models"]
        if not set(pair).issubset(self._parallel_ready_models()):
            return set()
        if any(self._runtime.get(mid,self._runtime_fingerprint(mid)) is not runtime
               for mid,runtime in zip(pair,self._calibration_runtimes)):
            return set()
        return set(pair)

    async def _calibrate_concurrency(self,msg):
        pair=msg.get("models")
        if (not self._auto_concurrency or self._slots is None or self._parallel_busy()
                or not isinstance(pair,list) or len(pair)!=2
                or not all(isinstance(m,str) for m in pair) or pair!=sorted(set(pair))
                or not set(pair).issubset(self._parallel_ready_models())
                or self.policy is None or not set(pair).issubset(self.policy)
                or self._parallel_broken):
            raise RuntimeError("Calibration not eligible")
        headroom=self._parallel_headroom()
        if headroom is None or headroom<2*self._parallel_extra_bytes():
            raise RuntimeError("Insufficient calibration RAM headroom")
        self._calibration=None
        self._calibration_until=0
        self._calibration_runtimes=()
        self._activity("benchmarking",pair[0],"concurrency calibration")
        # Only backends with uncertain in-flight HTTP work need destructive
        # cleanup. Refusing RAM before a probe must not unload healthy models.
        uncertain=set()
        async with httpx.AsyncClient(timeout=BUDGET,trust_env=False) as client:
            async def probe(mid):
                started=time.monotonic()
                uncertain.add(mid)
                response=await client.post(
                    f"http://127.0.0.1:{self._backend_port(mid)}/completion",
                    json={"prompt":"Continue this sequence: 1, 2, 3, 4, 5,",
                          "n_predict":TOKENS,"temperature":0,"ignore_eos":True,
                          "cache_prompt":False,"stream":False})
                # A complete HTTP reply means the backend request is terminal,
                # even if its status or timing schema is unsuitable for scoring.
                uncertain.discard(mid)
                response.raise_for_status()
                timings=response.json().get("timings",{})
                return timings.get("predicted_n"),time.monotonic()-started
            try:
                report=await measure(tuple(pair),probe,cgroup_memory_used,memory_limit())
            except BaseException:
                # A cancelled HTTP request does not prove its generation stopped.
                # Stop the two isolated backends before releasing maintenance.
                try:
                    for mid in sorted(uncertain):
                        await self.unload(mid)
                except BaseException:
                    self._parallel_broken=True
                    if self._parallel_session is not None:
                        await self._parallel_session.close(code=1011)
                    raise
                raise
        self._calibration=evaluate(report,tuple(pair),memory_limit())
        self._calibration_runtimes=tuple(self._runtime.get(mid,self._runtime_fingerprint(mid)) for mid in pair)
        self._calibration_until=time.monotonic()+TTL
        return report

    async def _parallel_admit(self,ws,cmd):
        cid,mid=cmd.get("id"),cmd.get("model")
        payload=cmd.get("payload")
        async with self._slot_lock:
            slots=self._slots
            if (slots is None or self._parallel_session is not ws or self._parallel_broken
                    or self.lock.locked() or self._prefetch_active is not None
                    or any(t not in slots.active for t in self.tasks)):
                await self._reject_run(ws,cid,"worker_busy","Worker unavailable for concurrent inference")
                return
            if not isinstance(cid,str) or not re.fullmatch(r"[a-f0-9]{32}",cid):
                await self._reject_run(ws,cid,"invalid_inference","Invalid request ID")
                return
            if cid in slots.seen or cid in self._prefetch_seen:
                return
            if (not isinstance(mid,str) or mid not in CATALOG or not isinstance(payload,dict)
                    or len(json.dumps(payload))>256*1024):
                await self._reject_run(ws,cid,"invalid_inference","Invalid inference")
                return
            if self._auto_concurrency and mid not in self._calibrated_models():
                await self._reject_run(ws,cid,"runtime_not_ready","Model pair has no valid concurrency calibration")
                return
            wait=cmd.get("queue_wait_ms")
            if wait is not None and (type(wait) is not int or not 1<=wait<=600000):
                await self._reject_run(ws,cid,"invalid_inference","Invalid queue deadline")
                return
            now=time.monotonic()
            run=Run(cid,mid,self._parallel_extra_bytes(),now+(wait/1000 if wait is not None else 15))
            outcome=slots.offer(run,ready=self._parallel_ready_models(),
                                ram_headroom=self._parallel_headroom(),now=now,
                                allow_prefetch=wait is not None)
            if outcome not in ("active","prefetch"):
                await self._reject_run(ws,cid,"runtime_not_ready","Concurrent admission unavailable")
                return
            self._parallel_payloads[cid]={**payload,"model":mid}
            await self.send(ws,{"type":"accepted","id":cid,"queued":outcome=="prefetch"})
            if outcome=="active":
                await self._parallel_launch(ws,run)

    async def _parallel_launch(self,ws,run):
        # Called under the admission lock. Wait until the coroutine has
        # entered its cancellation handler before the receiver accepts cancel.
        entered=asyncio.Event()
        payload=self._parallel_payloads.pop(run.id)
        task=asyncio.create_task(self._parallel_run(ws,run,payload,entered))
        self.tasks[run.id]=task
        task.add_done_callback(lambda t:self._prefetch_driver_done(ws,t))
        await entered.wait()

    async def _parallel_run(self,ws,run,payload,entered):
        cid,mid=run.id,run.model
        slots=self._slots
        terminal={"type":"end","id":cid,"status":200}
        started=False
        entered.set()
        try:
            if (slots.closed or self._parallel_session is not ws
                    or time.monotonic()>=run.deadline or mid not in self._parallel_ready_models()):
                raise RuntimeError("Concurrent runtime no longer ready")
            runtime=self._runtime.get(mid,self._runtime_fingerprint(mid))
            if runtime is None:
                raise RuntimeError("Concurrent runtime disappeared")
            self._runtime.record_use(runtime)
            self._sync_runtime(mid)
            self.last_used[mid]=time.time()
            self._save_state()
            self._activity("generating",mid,"inference")
            started=True
            await self.send(ws,{"type":"started","id":cid})
            await self._inference_stream(ws,cid,mid,payload,send_end=False)
            self._diag("inference","inference_end",model=mid)
        except asyncio.CancelledError:
            terminal={"type":"cancelled","id":cid}
        except Exception as exc:
            self._diag("inference","inference_failed",level="error",model=mid)
            code=self._inference_error_code(exc,"backend" if started else "prepare")
            terminal={"type":"error","id":cid,"error":"Inference failed: "+code,
                      **({"code":code} if self._reliability_negotiated else {})}
        self._parallel_finishing.add(cid)
        try:
            if started and terminal["type"]!="end":
                # Never acknowledge cancellation until that model's backend
                # is stopped. Other model processes are not touched.
                async with self.lock:
                    await self.unload(mid)
            async with self._slot_lock:
                slots.release(cid)
                self.tasks.pop(cid,None)
                if self._parallel_session is ws and not slots.closed:
                    await self.send(ws,terminal)
                    await self._parallel_promote(ws)
                    if not self._parallel_busy():
                        self._activity("idle")
                    await self.telemetry(ws)
        except BaseException:
            self._parallel_broken=True
            slots.fence()
            raise
        finally:
            self._parallel_finishing.discard(cid)

    async def _parallel_promote(self,ws):
        slots=self._slots
        if slots is None or slots.pending is None:
            return
        status,run=slots.promote(ready=self._parallel_ready_models(),
                                 ram_headroom=self._parallel_headroom(),now=time.monotonic())
        if status=="active":
            await self._parallel_launch(ws,run)
        elif status=="rejected" or (status=="waiting" and not slots.active):
            if run is None:
                run=slots.cancel_pending(slots.pending.id)
            self._parallel_payloads.pop(run.id,None)
            await self._reject_run(ws,run.id,"runtime_not_ready","Concurrent prefetch unavailable")

    async def _parallel_cancel(self,ws,cid):
        async with self._slot_lock:
            slots=self._slots
            if slots is None or cid not in slots.seen:
                return False
            if slots.cancel_pending(cid) is not None:
                self._parallel_payloads.pop(cid,None)
                await self.send(ws,{"type":"cancelled","id":cid})
            elif cid in slots.active:
                task=self.tasks.get(cid)
                if task is not None and cid not in self._parallel_finishing and not task.cancelling():
                    task.cancel()
            else:
                await self.send(ws,{"type":"cancelled","id":cid})
            return True

    async def _stop_parallel(self):
        slots=self._slots
        self._parallel_session=None
        self._auto_concurrency=False
        self._calibration=None
        self._calibration_runtimes=()
        self._calibration_until=0.0
        if slots is not None:
            slots.fence()
            # Include tasks already completing cleanup after a fence.
            tasks=[(cid,task) for cid,task in self.tasks.items() if cid in slots.seen]
            for cid,task in tasks:
                if not task.done() and not task.cancelling() and cid not in self._parallel_finishing:
                    task.cancel()
            await asyncio.gather(*(task for _,task in tasks),return_exceptions=True)
            for cid,_ in tasks:
                self.tasks.pop(cid,None)
        self._slots=None
        self._parallel_payloads.clear()
        self._parallel_finishing.clear()

    async def _reject_run(self,ws,cid,code,message):
        await self.send(ws,{"type":"error","id":cid,"error":message,
                            **({"code":code} if self._reliability_negotiated else {})})

    async def _accept_prefetch(self, ws, cmd):
        """One pending envelope, in-memory only, scoped to this WSS session."""
        cid=cmd["id"]
        if not re.fullmatch(r"[a-f0-9]{32}",cid):
            await self._reject_run(ws,cid,"invalid_inference","Invalid request ID")
            return
        if (self._slots is not None and cid in self._slots.seen):
            return
        if cid in self._prefetch_seen or (self._prefetch_active and self._prefetch_active["id"]==cid) or (self._prefetch_next and self._prefetch_next["id"]==cid):
            return  # Do not execute duplicate IDs or terminate a live request.
        if self._prefetch_session is not ws or self._parallel_busy():
            await self._reject_run(ws,cid,"worker_busy","Session not ready or concurrent inference busy")
            return
        mid=cmd.get("model")
        payload=cmd.get("payload")
        if (mid not in CATALOG or (self.policy is not None and mid not in self.policy)
                or not isinstance(payload,dict) or len(json.dumps(payload))>256*1024):
            await self._reject_run(ws,cid,"invalid_inference","Invalid inference")
            return
        waiting=self._prefetch_active is not None
        if self._prefetch_next is not None or (not waiting and self.tasks):
            await self._reject_run(ws,cid,"worker_busy","Worker busy")
            return
        cmd=dict(cmd)
        # Ignore private internal fields on the wire. Only a bounded
        # relative deadline is accepted from the proxy.
        cmd.pop("_queue_deadline",None)
        cmd.pop("_prefetch_warm_required",None)
        wait=cmd.get("queue_wait_ms")
        if wait is not None:
            if type(wait) is not int or not 1<=wait<=600000:
                await self._reject_run(ws,cid,"invalid_inference","Invalid queue deadline")
                return
            cmd["_queue_deadline"]=time.monotonic()+wait/1000
        if waiting and not self._prefetch_terminal:
            different=self._prefetch_active["model"]!=mid
            if wait is None or (different and not (self._runtime_negotiated and self._model_ready(mid))):
                await self._reject_run(ws,cid,"runtime_not_ready","Invalid prefetch")
                return
            if different:
                cmd["_prefetch_warm_required"]=True
        self._prefetch_seen[cid]=None
        while len(self._prefetch_seen)>1024:
            self._prefetch_seen.popitem(last=False)
        # Receiver serializes admission and cancellation. The driver cannot
        # promote a not-yet-acknowledged envelope: there is no await between
        # committing it to the slot and launching the driver.
        await self.send(ws,{"type":"accepted","id":cid,"queued":waiting})
        # The old request may finish while sending the ACK. Re-evaluate the
        # active slot, so a now-idle worker starts immediately.
        if self._prefetch_active is None:
            self._prefetch_active=cmd
            self._prefetch_cancel=False
            self._prefetch_terminal=False
        else:
            self._prefetch_next=cmd
        if self._prefetch_driver is None or self._prefetch_driver.done():
            self._prefetch_driver=asyncio.create_task(self._drive_prefetch(ws))
            self._prefetch_driver.add_done_callback(lambda task: self._prefetch_driver_done(ws,task))

    def _prefetch_driver_done(self,ws,task):
        exc=task.cancelled() or task.exception() is not None
        if exc and self._prefetch_session is ws:
            # A failed ACK/driver is a session failure, not a dropped job.
            asyncio.create_task(ws.close(code=1011))

    async def _drive_prefetch(self,ws):
        while self._prefetch_session is ws and self._prefetch_active is not None:
            cmd=self._prefetch_active
            cid=cmd["id"]
            try:
                if self._prefetch_cancel:
                    self._prefetch_terminal=True
                    await self.send(ws,{"type":"cancelled","id":cid})
                elif cmd.get("_queue_deadline",float("inf"))<=time.monotonic():
                    self._prefetch_terminal=True
                    await self._reject_run(ws,cid,"prefetch_expired","Prefetch deadline expired")
                else:
                    child=asyncio.create_task(self.inference(ws,cmd))
                    self._prefetch_child=child
                    self.tasks[cid]=child
                    try:
                        await child
                    except asyncio.CancelledError:
                        if self._prefetch_session is not ws or not self._prefetch_cancel:
                            raise
                        # Stop the old backend before confirming cancellation.
                        # No stale generation can share the next runtime slot.
                        async with self.lock:
                            if self._runtime is not None:
                                await self.unload(cmd["model"])
                            else:
                                await self.unload()
                        self._prefetch_terminal=True
                        await self.send(ws,{"type":"cancelled","id":cid})
            finally:
                self.tasks.pop(cid,None)
                self._prefetch_child=None
            if self._prefetch_session is ws:
                self._prefetch_active=self._prefetch_next
                self._prefetch_next=None
                self._prefetch_cancel=False
                self._prefetch_terminal=False

    async def _retract_prepared(self,ws,cid):
        """Remove only a still-prepared envelope; never cancel active work.

        Promotion and this check-and-clear have no intervening await, so
        exactly one can win on the session's event loop. The duplicate-ID
        tombstone remains. A generic cancel ACK is not a retract ACK.
        """
        if (self._prepared_negotiated and self._prefetch_session is ws
                and self._prefetch_next is not None
                and self._prefetch_next["id"]==cid):
            self._prefetch_next=None
            await self.send(ws,{"type":"retracted","id":cid})
        else:
            await self.send(ws,{"type":"retract_denied","id":cid})

    async def _cancel_prefetch(self,ws,cid):
        if self._prefetch_next and self._prefetch_next["id"]==cid:
            self._prefetch_next=None
            await self.send(ws,{"type":"cancelled","id":cid})
        elif self._prefetch_active and self._prefetch_active["id"]==cid:
            self._prefetch_cancel=True
            if self._prefetch_child is not None and not self._prefetch_child.done():
                self._prefetch_child.cancel()
        elif cid in self._prefetch_seen:
            # Already completed/cancelled, no execution remains for this ID.
            await self.send(ws,{"type":"cancelled","id":cid})

    async def _stop_prefetch(self):
        # Fence promotion before cancelling children on disconnect. Never
        # replay work across connections, including an accepted pending job.
        self._prefetch_session=None
        self._prefetch_next=None
        if self._prefetch_driver is not None:
            self._prefetch_driver.cancel()
            await asyncio.gather(self._prefetch_driver,return_exceptions=True)
        self._prefetch_driver=None
        self._prefetch_active=None
        self._prefetch_child=None
        self._prefetch_cancel=False
        self._prefetch_terminal=False
        self._prefetch_seen.clear()
        self._prefetch_enabled=False
        self._prepared_negotiated=False

    async def _receive_ws_messages(self, ws):
        """Handle authenticated commands; no arbitrary proxy-side shell actions."""
        async for raw in ws:
            cmd = json.loads(raw)
            cid, kind = str(cmd.get("id") or ""), cmd.get("type")
            if kind == "diagnostic_ack":
                self._ack_diag(cmd.get("seq"))
            elif kind == "policy":
                await self.receive_policy(ws, cmd)
            elif kind == "update_available":
                queue_host_update_notice(cmd.get("revision"))
            elif kind == "retract" and cid and self._prepared_negotiated:
                await self._retract_prepared(ws,cid)
            elif kind == "cancel":
                if await self._parallel_cancel(ws,cid):
                    continue
                if self._prefetch_enabled:
                    await self._cancel_prefetch(ws,cid)
                task = self.tasks.get(cid)
                if task and (not self._prefetch_enabled or self._prefetch_active is None or self._prefetch_active["id"]!=cid):
                    task.cancel()
            elif kind == "run" and cid and cmd.get("concurrent_run") is True:
                await self._parallel_admit(ws,cmd)
            elif kind == "run" and cid and self._prefetch_enabled:
                await self._accept_prefetch(ws,cmd)
            elif kind in ("command", "run") and cid:
                if len(self.tasks) >= 1 or self._prefetch_active is not None or self._parallel_busy():
                    await self.send(ws, {"type": "error", "id": cid,
                                         "error": "Worker busy"})
                    continue
                task = asyncio.create_task(
                    self.command(ws, cmd) if kind == "command"
                    else self.inference(ws, cmd))
                self.tasks[cid] = task

    async def run(self):
        parts = urlsplit(PROXY)
        if parts.scheme != "https" or not parts.netloc:
            raise RuntimeError("Proxy address must be HTTPS")
        url = urlunsplit(("wss", parts.netloc, parts.path.rstrip("/") + "/compute/ws", "", ""))
        self._activity("connecting")
        identity = await self.credentials()
        delay = 2
        while True:
            begun = time.monotonic()
            connection_error = None
            self._reconnect_count = min(100_000_000, self._reconnect_count + 1)
            try:
                # Keep 20-second pings (for reverse-proxy idle timeouts), but
                # tolerate a short CPU/network scheduling stall before dropping
                # an otherwise healthy long-running inference session.
                async with connect(url, max_size=2 * 1024 * 1024,
                                   ping_interval=20, ping_timeout=90) as ws:
                    await self.send(ws, {"type": "auth", **identity, "protocol": 1,
                                         "catalog_protocol": 1, "update_protocol": 1,
                                         "prefetch_protocol": 1,"reliability_protocol":1,"prepared_protocol":1,
                                         **({"runtime_protocol":1, "smart_preload_protocol":1} if self._runtime is not None else {}),
                                         **({"concurrency_protocol":2} if self._parallel_max>1 and not self._parallel_broken else {}),
                                         "build_revision": os.getenv("WORKER_BUILD_REVISION", "")})
                    msg = json.loads(await asyncio.wait_for(ws.recv(), 20))
                    if msg.get("type") != "auth_ok":
                        raise RuntimeError("Authentication rejected")
                    self._reliability_negotiated=type(msg.get("reliability_protocol")) is int and msg["reliability_protocol"]==1
                    self._prefetch_enabled = type(msg.get("prefetch_protocol")) is int and msg["prefetch_protocol"]==1
                    self._prepared_negotiated=(self._prefetch_enabled and self._reliability_negotiated
                        and type(msg.get("prepared_protocol")) is int and msg["prepared_protocol"]==1)
                    self._prefetch_session = ws if self._prefetch_enabled else None
                    self._runtime_negotiated = (self._runtime is not None and self._prefetch_enabled
                        and type(msg.get("runtime_protocol")) is int and msg["runtime_protocol"]==1)
                    if (self._runtime_negotiated and self._parallel_max>1 and not self._parallel_broken
                            and type(msg.get("concurrency_protocol")) is int and msg["concurrency_protocol"]==2):
                        self._slots=SlotManager(self._parallel_max,cpu_budget=cpu_count(),
                                                threads_per_run=self._inference_threads,shared_cpu=True)
                        self._parallel_session=ws
                        self._auto_concurrency=True
                    self.connected = True
                    self._wss = ws
                    self._connected_since = int(time.time())
                    self._activity("idle")
                    self._diag("network", "connected")
                    heart = asyncio.create_task(self.heartbeat(ws))
                    diagnostics = asyncio.create_task(self._send_diagnostics(ws))
                    receiver = asyncio.create_task(self._receive_ws_messages(ws))
                    runtime = asyncio.create_task(self._live_runtime(ws))
                    try:
                        # A failed heartbeat or diagnostic sender used to die
                        # silently while the socket remained "connected".
                        # Monitor all session tasks and reconnect on failure.
                        done, _ = await asyncio.wait(
                            (receiver, heart, diagnostics),
                            return_when=asyncio.FIRST_COMPLETED)
                        for task in done:
                            cause = ("heartbeat_failed" if task is heart else
                                     "diagnostics_failed" if task is diagnostics
                                     else "transport_error")
                            if task.cancelled():
                                connection_error = cause
                                continue
                            try:
                                task.result()
                            except Exception as exc:
                                # Preserve the receiver's typed close cause. The
                                # previous generic transport_error masked ping
                                # deadlines and server close codes in telemetry.
                                connection_error = (websocket_close_code(exc)
                                                    if task is receiver else cause)
                                raise
                        if receiver not in done:
                            connection_error = ("heartbeat_failed" if heart in done
                                                else "diagnostics_failed")
                        else:
                            close_code = getattr(ws, "close_code", None)
                            connection_error = ("clean_close" if close_code in
                                                (1000, 1001) else "server_restart"
                                                if close_code == 1012 else "transport_error")
                    finally:
                        heart.cancel()
                        diagnostics.cancel()
                        receiver.cancel()
                        runtime.cancel()
                        if self.reconcile_task and not self.reconcile_task.done():
                            self.reconcile_task.cancel()
                            await asyncio.gather(self.reconcile_task, return_exceptions=True)
                        self.reconcile_task = None
                        await self._stop_prefetch()
                        await self._stop_parallel()
                        for task in self.tasks.values():
                            task.cancel()
                        await asyncio.gather(
                            heart, diagnostics, receiver, runtime, *list(self.tasks.values()),
                            return_exceptions=True)
                        self.tasks.clear()
                        self._runtime_negotiated=False
                        self.connected = False
                        self._wss = None
                        self._connected_since = 0
                        self._activity("disconnected")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                connection_error = connection_error or websocket_close_code(exc)
            # A stable session resets exponential backoff. Short repeated
            # flaps progressively back off, with small per-worker jitter to
            # avoid a synchronized reconnect storm after a proxy restart.
            duration = time.monotonic() - begun
            if duration >= 120:
                delay = 2
            reason = connection_error or "unknown_error"
            self._last_disconnect_code = reason
            self._last_disconnect_at = int(time.time())
            self._diag("network", reason,
                       level="info" if reason in ("clean_close", "server_restart")
                       else "warning")
            print(f"Disconnected: {reason}", flush=True)
            self.connected = False
            self._wss = None
            self._connected_since = 0
            self._activity("disconnected")
            await asyncio.sleep(delay + secrets.randbelow(500) / 1000)
            delay = min(60, delay * 2)


if __name__ == "__main__":
    asyncio.run(Worker().run())
