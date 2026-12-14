# Usage Analytics

Admin-only /admin/usage, /admin/usage/data and /admin/usage/export.csv.
Existing SQLite logs, no additional service or upstream calls. UTC time
range (up to 366 days) uses completed log creation time. Request IDs are
deduplicated; legacy rows without IDs remain individual records. API key
names are labels, not personal accounts; shared keys cannot be split by user.
Requested route may be a direct model alias. Summed request durations may
overlap and are not wall-clock utilization. Provider attempt metrics include
retries and preflight records; orphan attempts without a selected completed
request are excluded. Tokens are provider-reported, persisted with existing
attempts in chat/Responses and direct provider playground paths. Older missing
usage, local compute and paths without usage readers remain unknown. Cached
and reasoning tokens are subsets. The final-provider breakdown attributes
all attempt tokens to the completed request; the actual upstream breakdown
shows each provider/model separately. No inferred billing or quota deltas.
No prompts, outputs, raw keys or error text are returned. Existing retention
applies. CSV exports the current table page; JSON exposes summary, timeline,
page and bounded breakdowns.
