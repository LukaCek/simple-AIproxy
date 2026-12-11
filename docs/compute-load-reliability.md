# Compute load reliability (5.4–5.7)

Reference benchmark: 820 requests in four exported runs on 2026-12-11.
Only 288 contained visible text and TTFT, 362 returned empty HTTP 200, 170
returned queue timeout HTTP 503. Text present is not proof of a complete
response; the benchmark client must also require a terminal SSE [DONE] and
reject explicit error events. Estimated token counts are not real usage.

## 5.4 Worker update discovery
Read the actual fixed GHCR latest OCI index, both Linux image manifests and
digest-verified configs. Require identical embedded build revision on AMD64
and ARM64. Do not equate any successful main commit with a published image.
Expose last attempted check, last successful check, source and bounded errors.
Retry failed WSS advisory sends; preserve last verified revision during registry
failure. Host listener and timer retain their existing safe idle checks,
rollback and local Docker control. No forced reboot or arbitrary remote command.

## 5.5 Stream reliability
Delay successful HTTP headers until a complete valid upstream SSE frame.
Before headers, map compute failures to real HTTP errors; after headers,
send a sanitized SSE error and withhold [DONE]. Buffer at most one bounded
event, preserve valid frame bytes, and require worker terminal status before
forwarding [DONE]. Incomplete/empty streams fail rather than report success.
Cancellation, consent, session fences, no replay, and one shared prefetch
are preserved. This may delay headers until the first worker data; upstream
CDN idle timeouts and client read timeouts remain separate concerns.

## 5.6 Smart queue scheduling
Within compatible FIFO pools, rank by fresh residency and measured prompt,
generation and load costs; estimates computed once per request. Preserve
idle-first except when a known warm prefetch is predicted to be substantially
faster than every eligible cold idle replica (20% plus 5s margin, remaining
queue deadline guard). Do not reorder earlier waiting requests or substitute
models. Unknown/stale data uses existing phase order. Track warm/cold
assignment counts. No additional queue or process.

## 5.7 Adaptive admission
Default shadow: observe predicted impossible waits, without rejecting any
additional traffic. Use at least 8 same-session recent successful observations
in matching model/workload/warmth bucket; minimum residual must exceed twice
the remaining queue budget and 10 seconds. Parallel, maintenance and unknown
leases cannot create a rejection. Bounded history, no prompts. Shadow outcome
counters distinguish eventual admission and deadline expiration.
Persisted admin API /admin/api/compute/admission and MCP set_admission_mode
support off/shadow/enforce. Only enable enforce after real shadow evidence;
a statistical estimate can be wrong. Existing 60s queue budget, capacity 256,
one prefetch, trust, and hard hardware limits remain unchanged.

## Release gates
Exact-head proxy/worker regression tests and both native image builds.
Production: wait for empty queue, check published revisions and worker
readiness, test bounded successful and failure paths. A comparable mixed
streaming benchmark requires the original benchmark client with fixed prompt
mix, arrival schedule, terminal classification and isolated load conditions.
Do not claim calibrated throughput or a matched production comparison without
those measurements. Do not intentionally overload other users.
