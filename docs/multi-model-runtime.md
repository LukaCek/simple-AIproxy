# Multi-model runtime manager v1

The worker remains one container, one WSS session, one active inference and at
most one prefetched request. No extra service, database, GPU dependency or
parallel generation. The default is Auto (at most four, subject to RAM admission). A pre-update
Compose value of 1 without a pin is treated as the legacy default and
migrates on worker image update. Historical explicit 1 is indistinguishable
from the old generated default; to retain it, set both
`WORKER_MAX_LOADED_MODELS=1` and `WORKER_MAX_LOADED_MODELS_PINNED=true`.
Explicit 2, 3 and 4 are preserved. After a manual setting change, recreate
the worker without deleting volumes. The setup wizard
offers the same option. Do not change the existing Docker RAM or CPU limits.

Each resident model owns a private loopback llama-server process and a
bounded port allocated from 18228–18231; no exposed ports. The existing
worker lock serializes model downloads, maintenance, model loads, tests
and inference. A request to an already-ready model reuses its process.
A cold request may load the requested model only after the previous
inference ends. LRU eviction selects unprotected idle models; their
verified GGUF files stay on disk. All resident and prefetched model files
are protected from storage eviction. Policy/catalog updates invalidate
changed or disallowed runtimes; reconciliation defers when requests are
pending. Models with context >4096 are loaded in isolation in this first
version. No proactive preloading of every selected model; self-test,
explicit Load and actual inference can warm models.

RAM admission retains the existing file-size/runtime estimate and adds a
per-runtime reservation ledger, charge-back of resident GGUF file sizes
against reclaimable-adjusted availability, live host/cgroup limits and
a shared margin of at least 10% of the worker limit. Unknown cgroup
usage prevents additional residency. Checks run before launch and after
health readiness. This is conservative estimation, not a proof that a
particular combination fits under all workloads; host memory pressure,
mmap, KV and allocation spikes can still force OOM. Per-process RSS is
reported when available; estimated reserved RAM is not actual RSS, and
RSS values should not be summed as exact container usage. Larger context
models are isolated until peak memory can be measured. Failed startup or
cancelled generation stops/reaps only the affected process. Inference
failures retain the no-replay-after-dispatch rule.

Worker/proxy negotiate runtime_protocol=1 alongside prefetch_protocol=1.
Multi-model warm routing uses bounded, session-local ready-model telemetry.
Cross-model prefetch requires a fresh (<=30s) negotiated warm target and
the worker revalidates readiness before execution; it never loads a
different cold model as a prefetch. A single prefetched envelope is shared
by all resident models. Older workers/proxies keep their previous protocol.
Setting AIPROXY_COMPUTE_MULTI_RUNTIME_ENABLED=0 on the proxy disables
negotiation, not the local worker's residency setting. To revert worker
behavior, set WORKER_MAX_LOADED_MODELS=1 and
WORKER_MAX_LOADED_MODELS_PINNED=true, then recreate the container.

The existing Compute Nodes UI and read-only MCP list_workers expose
loaded model IDs, max loaded count, RAM estimates, optional RSS, load
seconds and hits; no process ports or prompts in these fields. The
compatibility active/ready fields describe the last selected ready
runtime. Runtime counters are in memory. All process lifecycle tests
use fake child processes; WSS integration uses simulated workers.
Production opt-in and actual GGUF memory/throughput measurements are
separate from CI; start with two on VOBLAK, keep one active inference.

## Smart preload

The proxy checks for an opportunity every 30 seconds. It favors recently
requested models that are not already warm and, if no trusted worker is
ready, can warm a small approved model. It only uses a trusted idle worker
with an installed, self-tested model and a short measured startup time. No
model is downloaded or displaced speculatively. Already queued requests take
priority. An existing warm runtime must have an available warm replica
elsewhere before its worker is used for speculation. A request that arrives
during a warmup may still wait briefly; no extra inference or prefetch slot
is introduced. The worker enforces its own RAM admission and short deadline.
Retries for a model are backed off for five minutes. Disable automatic
warmups with `AIPROXY_COMPUTE_SMART_PRELOAD=0` on the proxy. This does not
disable retaining models in RAM after normal inference.
