# Dynamic prepared slots — negotiated protocol 1

One bounded global queue remains on the proxy. The worker's single sequential
prepared envelope still auto-promotes locally. New peers advertise
prepared_protocol=1 in both directions. A retract message is not a cancel:
it atomically removes ONLY the pending envelope before any await and keeps
its duplicate-ID tombstone; active or already completed IDs are denied.
Only a positive retracted ACK permits a new wire attempt with a fresh ID,
the same logical request ID and the original deadline. Loss, timeout,
negative ACK or started wins do not authorize replay. A provisional idle
destination lease holds no payload; cleanup releases it. Only one handoff
attempt is permitted per request. Legacy and calibrated parallel slots keep
the existing non-retractable behavior. No extra round trip on promotion.

Initially restrict movement to idle warm replicas with fresh telemetry,
same model and visibility, adequate predicted gain (at least 5 seconds and
20%, including handshake allowance), and no older compatible global waiter.
Unknown estimates do not authorize movement. Never move started work.
The original warm-only cross-model prefetch requirement remains. New peers
avoid prefetch when remaining active lease duration is unknown or beyond
the queue deadline. All RAM/CPU admission and policy checks remain.


## Diagnostics and residency
Compute HTTP success responses (including heartbeats) and immediate inference
errors expose X-Request-ID; immediate failures also carry X-Compute-Error.
Audit rows distinguish retracted attempts from actual inference and retain a
shared logical ID, prepared wait, and relocation count. Worker rejection and
backend HTTP/transport/timeouts now emit fixed safe categories, without raw
backend response bodies. Unknown underlying causes remain unknown; categories
are not proof of nonexecution. Pre-dispatch queue rejections retain normal
HTTP semantics. Stream errors continue to use explicit SSE errors and never
a fabricated DONE.

The scheduler ranks eligible prefetches by estimated remaining+service
duration, prefers a warm pending slot over substantially more expensive cold
idle loading when measured, and respects cooldown and maintenance. Runtime
eviction considers decaying demand across unload/reload, not just hits since
last load. No RAM admission formula, reservation ledger, protected runtime
or CPU limit is relaxed. Demand is bounded to 128 model records per worker;
it is an in-memory heuristic, including maintenance use.

Service estimates now prefer recent matching successful lease measurements
when at least four exist, including conditional remaining duration for a
still-running lease. Otherwise the bounded benchmark estimate is used.
The existing stricter admission-shadow estimator remains separate.
Regression coverage includes positive ACK, denial, promotion winning the
race, lost transport, missing ACK and caller cancellation.
