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
