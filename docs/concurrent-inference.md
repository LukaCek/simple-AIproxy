# Concurrent inference v1 — implementation staging

Baseline: d8f1943 / PR #81. This draft adds session-local admission primitives
and their tests. It does **not** enable concurrent inference, negotiate a new
protocol, or change the current scheduler. Do not merge as a completed feature.

## Required integration

- Explicit max concurrent inference setting defaults to 1. Auto is a bounded
  upper limit only, separate from Auto resident model count. Initially use
  distinct ready models; never run two requests on the same backend.
- Allocate actual llama-server threads (including batch processing) within the
  configured cgroup CPU budget. Measure peak memory under generation; admit
  only with known memory headroom after existing runtime reservations and a
  safety margin. Unknown data means no extra slot.
- Introduce a versioned WSS capability with per-run ACK/start/terminal states,
  session fencing, cancellation cleanup, and a single worker-wide prefetch.
  Maintain current protocol when either side does not support concurrency.
- Preserve global FIFO across compatible pools, existing provider ordering,
  privacy and policy, timeouts, one prefetch per worker, no post-dispatch replay.
  Maintenance, cold loads and Smart Preload remain exclusive in v1.
- Keep active and prefetched models protected from eviction. Never release a
  cancelled run's slot until its backend has stopped; a failure to confirm
  cleanup fences the session. Reconnect cannot replay pending jobs.
- Separate active/prefetch/maintenance telemetry, update GUI, TUI, setup and
  MCP; keep old clients compatible. Roll back to one active run.
- Verify concurrent SSE and cancellation/failure isolation with simulated WSS,
  full regression CI and both native Docker checks. Deploy only with concurrency
  disabled by default; enable two slots on a trusted canary only after
  resource and control-plane gates pass. Compare matched workloads and verify
  same-worker overlapping runs, not merely two simultaneous client calls.

## Step 5.0 evidence

The previous Auto residency release is deployed on VOBLAK and luka-PC.
On 2026-12-08, VOBLAK had 9B and 0.8B ready; luka-PC had a custom model ready.
No spare ready replica for VOBLAK's resident models was observed. The existing
Smart Preload scheduler deliberately skips such speculative work. No automatic
warmup event was found in the latest 200 worker events. Existing CI tests
cover queue priority, preservation of a last warm replica, retry backoff and
non-evicting speculative loads. Real automatic preload is not yet verified.
Do not bypass trust, replica, RAM or priority guards to obtain a test result.

## Current draft scope

`worker/inference_slots.py` is a synchronous, session-local ledger; callers
must serialize its mutations and provide fresh readiness and incremental RAM
headroom after resident reservations. It does not own subprocesses or WSS.
The test suite checks independent slots, same-model exclusion, one prefetch,
deadline, CPU cap, memory headroom, duplicate IDs and fencing. Worker/proxy
integration, actual process budgets, dashboards, native CI and production
acceptance remain separate gates.
