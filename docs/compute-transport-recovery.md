# Compute reliability 5.8–5.11

## Transport and timeout
Default global queue deadline is 300 seconds, bounded 0–600. An explicit legacy
environment value remains a fallback until the admin saves the central setting
at Compute Nodes (or the admin API /admin/api/compute/timeout, or MCP
set_compute_timeout). Existing requests retain their original deadlines.
Capacity remains 256; per-group queue budgets still apply.

HTTP streaming keeps actual immediate error statuses for the first 15 seconds
of preparation. If waiting longer, commit SSE headers and send standard comment
heartbeats every 15 seconds (including while waiting for the next worker frame).
No fake token, no fake [DONE], and no extra queue or inference. After headers,
errors are structured SSE data events. A correct client must reject explicit
error events and missing terminal [DONE] even with HTTP 200, and ignore comments
for TTFT/token counts. The response owns the pending preparation/read task and
cancels it on disconnect. A real Cloudflare long-wait test is a separate release
validation. Non-streaming requests are still subject to the external HTTP
read timeout: longer waits need a separately secured direct HTTPS transport or
an asynchronous job API. Neither is provisioned automatically here.

## RAM admission, failure recovery, residency
Negotiated reliability protocol 1 advertises a fresh, bounded per-model
admission plan (warm, cold, eviction required, blocked), eviction cost, and
recent cold-load estimates. It is advisory; it does not allocate memory.
The scheduler waits/skips temporarily blocked replicas and accounts for
residency costs; legacy workers retain the old behavior. Expired telemetry is
not evidence of an available or unavailable model. A failed worker/model gets
a bounded cooldown; RAM failures also pause new cold admissions to that worker,
while other warm models remain eligible. Only subsequent requests or
not-yet-dispatched waiters may select another compatible replica. A dispatched
request is never replayed, even if a worker claims it failed before generation.

The actual runtime manager rechecks existing RAM limits, conservative file
cache and reservation ledger, protected residents, and hard safety margins
before loading, after each eviction and after startup. Eviction preference
accounts for recency, measured loading time, hits and reserved bytes; no
speculative eviction, no increased memory/CPU caps, no extra service. Reported
memory details distinguish host availability, cgroup usage, reclaimable clean
file cache, estimated reservations and resident file size, not exact KV cache.
RAM planning can still be conservative or fail after a change in host pressure.
No production performance claim until measured.

## Diagnostics
ComputeInferenceAttempts gets a backward-compatible phases_json migration.
Request Logs detail shows global queue, dispatch-to-accept/start, storage,
loading, preparation, backend wall time and actual prompt/generation
timings/tokens when reported. Metrics may overlap and are not additive.
Missing data remains absent; no invented token counts. The audit is linked to
a proxy request ID and exposed via admin API/MCP. Pre-dispatch timeouts can
have no compute attempt; their original HTTP/SSE log records remain the source.

## Release gates
Exact-head proxy and worker tests, native AMD64/ARM64 builds, idle production
deployment, confirmed runtime queue timeout and upgraded workers. Verify a
slow real streaming request through the public endpoint, a bounded benchmark
with fixed workload, memory diagnostics and no repeat dispatch. Automatic
concurrency remains subject to existing calibration and is not forced.
