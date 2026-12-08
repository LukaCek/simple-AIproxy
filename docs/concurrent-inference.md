# Concurrent inference v1 (experimental, opt-in)

Baseline d8f1943 / PR #81. Implemented on the development branch; CI and production acceptance are separate gates.

- Proxy: AIPROXY_COMPUTE_CONCURRENT_ENABLED=1 (default 0).
- Worker: WORKER_MAX_CONCURRENT_INFERENCE=2 (default 1). Edit worker Compose and recreate only in an idle maintenance window; preserve volumes and CPU/RAM/disk limits. Explicit 1..4 or Auto, capped at four with initially one slot per two CPU cores.
- Multi-runtime workers only, negotiated prefetch/runtime/concurrency protocols, fresh telemetry, distinct warm models, contexts up to 4096. No same-model parallelism, no parallel cold loads or additional services.
- Each process uses a fixed share of threads for generation and batch processing. Worker revalidates policy, model readiness and live reclaimable-adjusted RAM, reserves a conservative additional 512 MiB per concurrent run and shared margin above resident reservations. Unknown cgroup memory fails closed. This estimate does not prove actual peak RAM.
- One worker-wide prefetch and global bounded queue. Idle workers first, then distinct warm slots, then prefetch. Maintenance and Smart Preload remain exclusive. Legacy sessions retain one active request.
- Per-run ACK/start/terminal states; independent process cleanup, session fencing on uncertain outcomes, no replay after dispatch. The shared WSS session is a common transport failure domain. No prompts or run identifiers in concurrency telemetry.
- Setup wizard, GUI/TUI/MCP expose slots; TUI shows active models. Multi-runtime CPU display uses container CPU, not fabricated aggregate throughput. Existing live runtime samples remain single-model.

## Rollback

Keep proxy switch off for initial deployment. To disable after opt-in set it to 0 and restart the proxy in a maintenance window; set worker limit to 1 and recreate worker to restore original thread allocation. No volumes removed.

## Step 5.0

Auto residency deployed on VOBLAK and luka-PC. On 2026-12-08 VOBLAK had 9B and 0.8B ready; luka-PC had a custom model ready. No spare ready replica for VOBLAK's resident models was observed. Smart Preload skips speculative work under this guard; no automatic warmup event found in the last 200 events. Existing CI covers queue priority, last warm replica, backoff and non-evicting speculative loads. Real automatic preload remains unverified. Do not bypass these guards.

## Release gates

Verify exact final PR head, full proxy/worker tests and native AMD64/ARM64 checks. Deploy with concurrency disabled by default; verify proxy and workers. Configure a single trusted canary through host Compose and proxy environment. Compare matched sequential vs parallel workloads on the same worker, actual overlapping start/end events, TTFT, tokens/s, CPU and peak cgroup memory. Verify prefetch, cancellation, failure isolation and reconnect in staging. Do not activate production-wide Auto until results pass.
