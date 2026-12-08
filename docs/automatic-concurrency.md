# Automatic concurrency v2 — bounded pair calibration

No new environment variables, no manual worker configuration, no additional services.
New workers offer protocol 2 automatically if they have a multi-model runtime
and at least two CPU cores. Old workers still function sequentially. Legacy v1
explicit opt-in is supported for old builds only. Generated Compose omits the
obsolete concurrency setting; new workers ignore it in existing installations.

One model retains the configured full thread budget; two processes share the
existing container CPU quota. This deliberately measures oversubscription and
memory bandwidth rather than guessing that dividing threads is faster. Never
raise the Docker CPU/RAM limits. For safety v2 initially admits at most two
distinct, already warm models and one shared prefetch per worker.

Proxy periodically selects a trusted idle worker with two warm supported models,
no global queue, no recent demand for the candidate models (120s), and predicted
short probe runtime. It reserves the same exclusive maintenance slot. No model
downloads or speculative eviction for calibration. A newly arriving request can
wait briefly; the benchmark is bounded to 20s plus backend cleanup. If a probe
is interrupted, stop the two isolated backends before releasing the reservation.
On disconnect no replay, approval expires. The central Compute Nodes mode is Auto by default; Off is persisted in the existing proxy config and stops admitting additional parallel runs without cancelling already-dispatched work. The same setting is exposed to the admin API and MCP operate scope. No container recreation is needed to change it. The proxy checks and worker independently
enforces live RAM, model readiness, matching runtime identities and calibration.
Calibration is retried at most once per worker per hour, selecting another eligible pair if the last attempt was not beneficial. Existing Smart Preload
remains independent. A worker may stay sequential if it never has two eligible
warm models; we do not force a disruptive warmup just to obtain a result.

Two rounds of identical 12-output-token synthetic native completion probes per
model, first serial then simultaneous. Compare total tokens / sum of sequential
request durations against total tokens / simultaneous wall clock. Require at least
15% improvement in both rounds and each individual completion rate at least 60%
of its sequential baseline. Unknown, incomplete or malformed token timings fail
closed. Require sampled actual cgroup peak below 90% of limit and the existing
conservative RAM reservations. Results are short-workload estimates, not proof
of long-context performance. One calibrated pair per session, expires after one
hour or if a runtime disappears; proxy scheduler does not use a second slot
until its own validated result and worker telemetry agree. No permanent proof
of throughput from one short calibration. Future work: longer and representative
context profiles, live performance decay and >2 slots.

## Release gates
Exact-head proxy/worker tests and native AMD64/ARM64 builds. Real calibration
and same-worker overlapping inference on trusted hardware must be verified
before claiming actual performance gain. Preserve queue, trust policy, cancellation,
and resource ceilings. If results are absent or negative, remain sequential.
