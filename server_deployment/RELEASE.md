# Production Reliability v2 — safe releases

This procedure updates an existing SimpleAI Proxy (single process) only, preserving
its bind-mounted database, config, environment and cache. No new services or daily
backup jobs are added. Production deployment is serialized by GitHub concurrency
and a host flock, and pins the supplied commit rather than pulling mutable latest.
The workflow promotes latest only after deployment checks pass.

## Release procedure

1. Confirm the current container and local immutable image, pull the exact tested
   commit, and tag the previous image locally for rollback.
2. Set an atomic expiring admission fence in the existing cache mount. New
   mutating/API requests get 503 + Retry-After; health reads and worker WSS
   remain available. Wait for two zero-activity samples (ASGI requests, tracked
   chat markers and compute queue reservations), at most 120 seconds. If busy or
   a check fails, abort before stopping the service. First rollout on a legacy
   image cannot fence new requests and observes chat/compute activity only;
   a final recheck and a 60-second graceful stop reduce but do not eliminate
   the risk of interrupting a just-arrived chat/audio/admin request.
3. Create a private pre-deploy snapshot in .release-backups using SQLite backup
   (including committed WAL data), copy config and .env, verify integrity,
   fsync and atomically publish metadata. No backup files leave the host.
   The current production layout mounts only app.db, not container WAL sidecars:
   the release refuses WAL mode before replacement rather than risk losing
   unmounted commits. The backup API supports WAL when all sidecars are visible;
   changing production DB mount layout requires a separate migration.
4. Recheck activity, stop gracefully, recreate only llm-proxy with exact SHA,
   and verify image ID, HTTP health, admin config, model policy/registry, live
   tracking, authenticated model list and real NPM HTTPS/OAuth routing.
5. On candidate failure stop it; automatically reinstall the old pinned image
   ONLY if current SQLite integrity and schema fingerprint match the snapshot.
   Verify the old image and the same health gates. The failed deploy still exits
   nonzero. If schema changed or rollback fails, report manual recovery required.
   Never overwrite the live DB, credentials or config from a snapshot automatically.
   The backup remains available for an explicit, offline restoration after
   checking for newer writes. No volume removal or image prune.
6. Remove the admission fence on exit; even after a hard crash it expires.
   Each snapshot records the candidate, previous ID, schema and result.
   Snapshots and rollback tags are retained; review disk space periodically.
   No automatic deletion or recurring backups by design.

The production host needs Docker Compose, Python 3, flock, timeout and curl.
The preflight fails closed if a snapshot or health verification is not possible.
Use GitHub rerun for the current main commit after a transient failure; do not
rerun stale revisions. Manual recovery must pin the reviewed image with
SIMPLEAI_PROXY_IMAGE and preserve the current database; never restore a snapshot
while the service is running. If the deployed image is healthy but latest
promotion fails, verify the live SHA before rerunning a release.

## Acceptance

Unit tests exercise real SQLite and middleware admission/cancellation. Hosted CI
runs isolated real Docker success, same-schema rollback and changed-schema refusal
with synthetic credentials and fixtures. Only the test's registry pull and external
NPM response are stubbed; actual production gates validate the live HTTPS routes.
No paid API or inference requests are made. Full CI and production SHA/health
verification are required before claiming a successful rollout.
