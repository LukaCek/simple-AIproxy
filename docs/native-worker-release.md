# Native worker publication

The PR still runs the complete Python verification and two native image builds.
The main-branch release builds each platform on its own native runner, in
parallel, using architecture-specific GHA caches (and importing the old shared
cache during migration). Neither platform is emulated via QEMU.

Each platform publishes by digest, with the exact source revision embedded.
The publish-index job requires both successful matrix jobs, validates the
resulting Linux platform set and publishes the revision tag before promoting
the complete index to latest. A failed platform does not publish latest.
The existing updater's verification of both image configurations is unchanged.
The workflow's per-ref cancellation continues to protect newer releases.

The Docker revision argument is placed after package install, Python
dependencies and copied worker files, so revision-only changes no longer
invalidate the expensive runtime dependency layers. CPU-only llama.cpp pin,
compiler settings and runtime safety limits are unchanged.

First native main release may be cold; GitHub Actions caches are branch-scoped.
Actual speedup must be measured from completed releases, including runner
queueing, registry upload and cache export time. No production service added.
