# Production Reliability v2 — 1.3 Routing Health Validator

The new diagnostic service observes configured chat and transcription groups. It uses
existing Codex candidate resolution and Compute model eligibility without advancing
round robin, initializing Compute tables, making provider requests, refreshing tokens,
reserving worker slots, or changing group/provider configuration. The production
router and the 1.2 error/retry policy are unchanged.

## Status meanings

- **READY**: at least one currently eligible path, based on existing metadata.
- **DEGRADED**: a usable path remains, but there are other warnings or unusable paths.
- **WAITING**: suitable Compute workers are occupied/draining and queueing is enabled.
- **UNAVAILABLE**: no eligible path is currently available.
- **INVALID**: empty, malformed, missing or cyclic group structure with no usable path,
  or a fatal validation defect (cycles, limits, invalid root preferences).
- **UNKNOWN**: insufficient or stale evidence, including stale catalog/worker data.

Private/public are evaluated independently. Private excludes Compute workers without
consent; external provider privacy behavior does not change. READY is not a live
provider guarantee, a statement about cloud data confidentiality, or validation of a
particular prompt, context length, tool call, or modality. Capabilities are reported
only when advertised; unlisted non-Codex models remain uncertain, whereas the fresh
Codex catalog is authoritative for account-specific routing. Existing cooldowns and
worker reservations are observed but never changed. Hermes keeps its 600-second
admission budget (or an explicitly configured stricter limit).

The validator captures periodically (60 seconds), at startup, and on-demand for
fresh admin and MCP reads, including after config or worker changes. No new outbound
requests, notifications, or persistent diagnostic tables are added. Reports are
bounded, and exceptions become UNKNOWN instead of breaking request processing.

## Access

- Groups page: read-only overview and per-group private/public details, manual
  suggestions, refresh every 60 seconds and a manual refresh button.
- Existing admin authentication protects GET /admin/api/routing-health.
- MCP read scope: list_group_health (paginated overview), get_group_health (select
  by group name and optionally kind chat/transcription). system_status includes
  the latest periodic summary with its timestamp.
- No tokens, credentials, raw provider URLs, prompts, or upstream error bodies in
  the diagnostic response. Manual configuration edits continue to use existing UI.

## Tests

Fake configured providers, synthetic Codex catalogs, SQLite state and simulated
worker connections cover group nesting and cycles, missing members/models, stale
catalogs and OAuth, independent STT, privacy, queue policy, worker state, API
read-only/authentication and no round-robin/cooldown mutation. The existing CI
runs the whole proxy and Compute release gate before merging/deployment.
