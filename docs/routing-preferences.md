# Group Routing Preferences v1

The existing `round_robin` and `fallback` strategies remain unchanged unless a group explicitly opts in through Admin → Model Groups → Routing Preferences. Reset removes the policy and restores legacy behavior. No existing groups are migrated or automatically edited.

Preferences are stored independently at top level in config.yml, so registry-managed groups (including free-models) retain preferences across overlay refreshes.

```yaml
routing_preferences:
  my-existing-group:
    profile: quota_saver
    provider_selection: prefer_workers
    max_queue_wait_seconds: 60
    allow_prefetch: false
```

- Any Provider (`any`): keep existing candidate order, except Fastest's explicit API-first rule.
- Prefer Workers (`prefer_workers`): stable worker-first partition; only existing eligible configured API providers can be used as fallback.
- Worker Only (`worker_only`): exclude all non-WSS providers, even if workers are busy or offline.
- Cloud / API Only (`cloud_only`): exclude WSS workers. Separately configured HTTP providers (including a LAN Ollama endpoint) are still API providers.
- Routing profiles: balanced, fastest, reliable, quota_saver. Health, quota and capability ranking remains advisory in Adaptive Routing Shadow mode. Fastest + Any prefers configured API providers, not a measured cloud latency comparison; explicit provider selection wins. Cloud Only is the strict way to exclude CPU workers.
- max_queue_wait_seconds: integer 0..600 or null. Null inherits the existing global timeout (normally 60s), except Fastest defaults to 0. One request-level budget across successive worker pools; after exhaustion an immediately free worker may still be admitted, but no additional queue wait. This is admission/prefetch wait, not an end-to-end inference or cold-model-load deadline.
- allow_prefetch: true, false or null. Null inherits enabled except Fastest. Zero wait disables prefetch even with true. The worker must also negotiate prefetch support.
- Only a pre-dispatch failure permits the existing fallback. Once a run is sent, an uncertain timeout/disconnect is not automatically replayed to another worker or cloud. SSE after headers may terminate instead of returning a new HTTP status.
- Policies apply to the requested group alias, not as an access-control policy on model IDs. Nested groups are member pools; their own preferences apply when requested directly. No new endpoints/models are added by a preference. Direct model IDs and local/auto retain existing semantics. To use workers in a mixed group, add the synthetic `compute` provider and a catalog `local/<id>` model in Members. Availability/privacy/policy/cooldowns still apply.
- The admin group Playground uses the same chat path for opted-in groups. Direct provider tests intentionally test a provider directly. Worker Only has no audio transcription backend; opted-in audio group aliases cannot escape their configured candidates through raw model lookup. The separate durable background model-profile/sidecar API is not the chat queue; a same-named opted-in group is rejected for new background=true requests.
- Admin save/reset requires authenticated same-origin JSON POST with X-SimpleAI-Admin-Action: 1 to /admin/api/routing-preferences. Body: {"group":"my-existing-group","preferences":{...}} (null resets). Config Editor validates the mapping before persistence. MCP list_groups exposes preferences, system_status reports enabled/invalid group counts. No new write MCP action. Configuration is evaluated at request admission, not retroactively on already dispatched jobs.
- No worker protocol/runtime change, additional services, paid inference probes, multi-model loading or concurrent generation. No active AI model substitution. Existing worker versions remain compatible.

