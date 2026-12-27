# Production Reliability v2 – error handling (1.2)

The request paths share a fixed error taxonomy in `error_policy.py`. No
database migration or routing group edit is required. New diagnostics placed in
existing error columns contain a versioned prefix, allowlisted code and bounded
numeric metadata, followed by a readable message. MCP returns structured
metadata for new rows; old rows retain the legacy classification.

- Hermes (`hermes-main`) gets one shared local admission budget of 600 seconds
  across worker pools. Explicit stricter group limits still win. The limit
  concerns queue admission, not inference duration or the client timeout.
- No new group members, no implicit cloud fallback, no context truncation.
- Connect/pool failures permit configured fallback if no response was received.
  Read/write timeouts, protocol failures, generic ambiguous 5xx/408 and invalid
  successful responses stop the request without replay. Explicitly structured
  503 overload rejections, 429, authentication rejections and the existing
  allowlisted validation fallback remain eligible under existing routing rules.
- New context/TPM diagnostics include estimated token count and limit. Only when
  all candidates were skipped for the same reason is a request rejected as
  context overflow (400) or excessive request token budget (413).
- Response validation preserves tool-call-only messages and valid buffered JSON
  from compatible providers. SSE truncation is logged as interrupted, never
  retried; a Responses stream no longer fabricates a successful end on EOF.
- Speech-to-text follows the conservative replay rules; speech synthesis remains
  single-attempt, with typed error logging and its existing audio validation.
- Background requests with uncertain execution or expired leases fail closed instead of being replayed. Explicitly safe transient errors retain the retry budget.
- Provider health and shadow routing stay observational; queue skips remain neutral.
- The API keeps a string `detail` and adds an OpenAI-style `error` object for new
  typed terminal errors. An interrupted HTTP 200 stream cannot change its status
  after headers were sent; use stream outcome rather than HTTP status alone.

Unit and integration tests use fake providers only. The existing production
release pipeline is responsible for full regression, backup, drain and rollout.
