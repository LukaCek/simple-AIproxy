# Compute and routing development roadmap

Last verified: 2026-12-08. Production baseline: main commit `d8f1943` (PR #81); development PR #82 is not a production release.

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
| 4 | Multi-model runtime manager + Smart Preload | Merged (#79, #81); Auto and multi-residency verified on real workers; automatic preload still needs a qualifying production test |
| 5 | Concurrent inference | Development PR #82; opt-in implementation and tests, exact-head CI and hardware acceptance pending |
| 6 | Capability benchmarking | Planned |
| 7 | Adaptive routing / smart model selection | Shadow foundation merged (#76); enforcement and integration pending |
| 8 | Production stabilization and staged activation | Planned |

Four of eight roadmap steps are merged. Step 5 is in development; neither a successful simulated test nor a merge with concurrency disabled is proof of real parallel inference.

Earlier foundations: Inference Reliability (#71), Provider Health Score (#72, observe-only), Circuit Breaker (#74, shadow), Quota Management (#75, observe-only), and Adaptive Routing v1 (#76, shadow). Do not treat shadow decisions as enforced routing.

## Current release and rollout

PR #79 introduced opt-in multi-model residency, conservative memory admission, LRU eviction, model-specific readiness/telemetry, cross-model warm prefetch, and per-runtime failure isolation. Proxy deployment and worker workflow for revision `8654019` both completed successfully. Production diagnostics on 2026-12-06 showed two connected workers on that revision; both were still configured for one resident model. This verifies rollout of the code, not actual multi-model residency.

PR #81 changed the residency default to Auto, capped at four with RAM admission, and introduced idle-only Smart Preload. On 2026-12-07 both VOBLAK and luka-PC reported two ready resident models and runtime reuse. Follow [multi-model-runtime.md](multi-model-runtime.md) for the current configuration and rollback. Explicit one-model pin requires `WORKER_MAX_LOADED_MODELS=1` and `WORKER_MAX_LOADED_MODELS_PINNED=true`.

## Next gates: finish step 5.0 and validate step 5

- [x] Merge Auto residency and verify both proxy and native worker CI.
- [x] Verify two real workers running the new revision and multiple ready models.
- [x] Review Smart Preload's existing regression coverage.
- [ ] Observe a genuine automatic preload with all eligibility conditions satisfied. On 2026-12-08 no safe spare warm replica was observed. Do not force eviction or bypass safeguards.
- [ ] Complete exact-head CI for concurrent inference (PR #82), including native AMD64/ARM64 builds.
- [ ] Deploy with concurrency disabled and verify existing inference compatibility.
- [ ] Opt in one trusted worker; compare matched sequential vs parallel requests with actual overlapping runs, peak RAM, CPU, throughput and latency.
- [ ] Enable Auto concurrency only after practical acceptance.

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
