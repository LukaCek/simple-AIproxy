# Compute and routing development roadmap

Last verified: 2026-12-06. Baseline: main commit `8654019` (PR #79).

## Design constraints

- Keep the proxy and existing worker deployment self-contained; no new services.
- Reliability and compatibility take precedence over throughput.
- Existing provider groups keep their legacy behavior unless explicitly opted in.
- The proxy owns the bounded global compute queue. Each worker may reserve at most one prefetched request; prefetch is not concurrent inference.
- Until a separate concurrency rollout is approved and validated, each worker executes one inference at a time.
- Preserve RAM/CPU/disk limits, trust policy, safe cancellation, and no replay after dispatch. Support AMD64 and ARM64.

## Progress

| Step | Scope | Status |
| --- | --- | --- |
| 1 | Global request queue | Merged (#77) |
| 2 | Negotiated one-item worker prefetch | Merged (#77) |
| 3 | Opt-in routing preferences and queue budgets | Merged (#78); legacy default retained |
| 4 | Multi-model runtime manager | Merged (#79); proxy deploy and worker CI successful; real multi-residency canary pending |
| 5 | Concurrent inference | Planned; design and validation gated on step 4 |
| 6 | Capability benchmarking | Planned |
| 7 | Adaptive routing / smart model selection | Shadow foundation merged (#76); enforcement and integration pending |
| 8 | Production stabilization and staged activation | Planned |

Four of eight roadmap steps are implemented, not four fully accepted production releases. Step 4 is awaiting hardware acceptance.

Earlier foundations: Inference Reliability (#71), Provider Health Score (#72, observe-only), Circuit Breaker (#74, shadow), Quota Management (#75, observe-only), and Adaptive Routing v1 (#76, shadow). Do not treat shadow decisions as enforced routing.

## Current release and rollout

PR #79 introduced opt-in multi-model residency, conservative memory admission, LRU eviction, model-specific readiness/telemetry, cross-model warm prefetch, and per-runtime failure isolation. Proxy deployment and worker workflow for revision `8654019` both completed successfully. Production diagnostics on 2026-12-06 showed two connected workers on that revision; both were still configured for one resident model. This verifies rollout of the code, not actual multi-model residency.

Follow [multi-model-runtime.md](multi-model-runtime.md) for the current configuration, compatibility, memory limits, and rollback. `WORKER_MAX_LOADED_MODELS=1` is the default; setting it to 2 is a separate operator opt-in.

## Next gate: finish step 4

- [x] Merge implementation and regression coverage.
- [x] Verify proxy deployment and AMD64/ARM64 worker build workflow.
- [x] Verify at least one production worker has adopted the new revision.
- [ ] Select one trusted canary with sufficient RAM; record baseline revision, memory limits and model load times.
- [ ] Set `WORKER_MAX_LOADED_MODELS=2` on that worker only, preserve existing container resource limits and volumes, and recreate it during an idle maintenance window.
- [ ] Run a bounded 9B → 0.8B → 9B test if both models fit and their contexts permit shared residency; otherwise select two eligible smaller models. Confirm both models remain ready, the second 9B request reuses the process, and no second simultaneous inference is dispatched.
- [ ] Verify runtime telemetry, RAM admission/rejection, LRU behavior and cross-model warm prefetch. Exercise cancellation, failure isolation and reconnect in staging before any disruptive production test.
- [ ] Check request outcomes and memory pressure; revert to one resident model if acceptance fails. Record measurements and outcome before advancing.

Known operational issues to investigate separately: repeated model startup crashes on a low-memory worker, historical unstable/offline connections, and interrupted requests around a proxy restart. The exact startup-crash cause is not established. Do not mask these issues by enabling parallel inference.

## Subsequent steps (proposed acceptance criteria)

**5. Concurrent inference:** first design and test a bounded, opt-in concurrency protocol, memory admission, per-request ownership, cancellation and backpressure. Keep the default at one active inference; preserve legacy worker compatibility and the existing prefetch limit. Do not enable production concurrency until resource measurements and staged failure tests pass.

**6. Capability benchmarking:** measure per-model load latency, prompt/generation throughput and peak memory under representative context sizes; keep hardware-specific results separate from estimates. Use measured capability in eligibility and ranking.

**7. Adaptive routing:** build on the existing shadow classifier and ranking, record proposed vs actual decisions, then enable only explicitly selected groups with fallback and rollback. Avoid changing default group semantics.

**8. Stabilization:** staged canaries, regression/compatibility checks, observability and operational rollback; activate new behavior incrementally only after acceptance gates.

## Related implementation documents

- [Compute scheduling and security](COMPUTE_SCHEDULING.md)
- [Global compute queue and prefetch](compute-queue.md)
- [Routing preferences](routing-preferences.md)
- [Multi-model runtime](multi-model-runtime.md)
- [Adaptive routing](adaptive-routing.md)
