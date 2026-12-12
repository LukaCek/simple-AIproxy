# Managed worker onboarding

Production Linux installation distinguishes enrollment from verified host
management. A transient systemd user unit probes Docker access before the
listener and timer are enabled. The helper can refresh stale docker-group
credentials with sg only for an account already authorized for that local
group; it never grants new membership itself. Missing sg or inaccessible
daemon may still need local repair or one logout/login. No arbitrary host
command protocol or mounted Docker socket is added.

For existing workers whose updater is absent or not reporting, use the
repair command under Workers > Settings. It preserves enrollment identity
and named volumes. Rename updates only the proxy display label, so no worker
restart or volume migration is required. Existing trust and model operations
remain available. Resource caps remain host-owned, not silently raised.

Compose-only installation cannot install host services automatically.
Host operators must adopt an updater once or use the platform's own safe
image management. Physical shutdown, missing network, insufficient memory
and missing host privileges cannot be fixed by a disconnected proxy.


## Retrying installation

New Linux installations are prepared in an atomic private directory. Retrying
the same one-line command finds that installation using a local hash of the
original enrollment code and bootstrap origin, even after enrollment consumes
the code. It does not create another node or replace the running container.
The installer shares the host updater lock while preparing and starting the
worker. It removes the consumed token from the local .env without forcing a
restart; the old container configuration may still contain the now-unusable
token until the next safe recreation.

A locally persisted identity is not proof of connectivity. Setup also checks
a fresh authenticated worker status snapshot and reports incomplete setup if
it cannot verify the connection. Model benchmarks are asynchronous and can
still be pending when setup completes. If enrollment never occurred and the
original code expired, a new authorized enrollment is required; the retry
mechanism does not bypass token expiry or replace an existing identity.
