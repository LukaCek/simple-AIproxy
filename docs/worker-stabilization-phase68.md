# Phase 6.8 — worker stabilization

## CPU compatibility
The pinned llama.cpp build previously used GGML_NATIVE=OFF, which does not
disable the default x86 AVX/AVX2/FMA/F16C/BMI2 options. VidovVidov reported
SIGILL during three different GGUF startups with no cgroup OOM kill increment.
The AMD64 image now packages two independent builds. The local launcher
selects optimized only when every advertised CPU has the required flags;
otherwise it selects the generic x86-64 build. ARM64 retains its existing
native architecture path. No new service, privileges or Docker socket.
A local operator can set WORKER_CPU_PROFILE=baseline for diagnosis.
CPU profile is an enum, not raw CPU info.

## Memory and retry rules
Small caps (<=3 GiB) use batch 128 / microbatch 64. Keep the approved model
context and conservative admission estimate unchanged until we have measured
the peak on real hosts. Do not lower context behind the routing layer or
increase host resource limits. A low-memory retry requires real headroom;
after 120 seconds, a >=256 MiB improvement can bypass the normal backoff.
Persistent SIGILL is quarantined until the backend revision/profile changes;
an explicit per-model admin test remains possible. Other failures retain the
existing exponential backoff. Cached model files and identities are unchanged.

## Upgrade and validation
Host updater implementation revision 2 reports drain/probe support separately
from image version. Legacy listeners report revision 1. The admin UI keeps
the repair command visible until revision 2 is reported with fresh status.
The repair takes the existing update lock before replacing or restarting a
managed listener; it defers when an image update is active. It never grants
privileges or installs a host script through WSS. Re-run the trusted repair
command locally once on the Linux workers after the proxy deploy. TrueNAS
uses its own image-update workflow; do not increase its memory cap or restart
while the storage pool is degraded.

Release gate: proxy CI, native AMD64/ARM64 worker build, CPU-selection tests,
both isolated real inference/recreation jobs (automatic and forced baseline,
3 GiB). Forced baseline on a modern CI runner is not proof of actual legacy
CPU compatibility. Verify one real 0.8B benchmark on VidovVidov after rollout;
if it still reports SIGILL, obtain local CPU flags and isolate the failing
instruction before attempting another build. Test one bounded local request
through production, verify request log and worker events, then repeat under
a controlled queue/cancellation test. No paid providers or policy changes.
Phase 7 is not part of this PR.
