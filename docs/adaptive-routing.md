# Adaptive Routing v1 (shadow only)

This release observes the already-resolved chat candidate list and records a
hypothetical recommendation. It cannot change order, model, privacy, retries,
payload, billing settings or quota enforcement. Existing group strategies and
worker placement stay unchanged. No additional inference requests.

## Optional configuration

Add a top-level section in the Config Editor (not inside a managed overlay).
Example identifiers below are placeholders; use exact existing provider/model
identifiers, or full worker node ID and catalog model ID. Do not copy fictional
capabilities into production: assess them on representative tasks first.

```yaml
adaptive_routing:
  groups:
    my-existing-group:
      profile: quota_saver
      allow_model_selection: true
  capabilities:
    my-provider:
      my-model:
        tier: medium
        tools: false
        vision: false
        structured: true
        reasoning: false
```

Supported profiles: balanced, fastest, reliable, quota_saver, local_first.
Tiers: easy, medium, hard. Capabilities are explicit, not inferred from parameter
count. Missing mappings remain unknown. Cross-model recommendations require
an existing configured group and explicit opt-in. The special codex and local/auto
resolvers retain their existing model selection boundaries. Without opt-in, only
the baseline model's equivalent candidates are ranked; this includes direct model
requests. The existing managed groups remain untouched when their registry refreshes.

Classification v1 is a bounded heuristic (not calibrated AI confidence).
Unknown or truncated context is conservative. Tool, image and oversized requests
may abstain until bounded, capability-aware preflight is available. The score uses
fresh cached Health/Quota/Circuit signals; unknown data is neutral. Cloud timing
is deliberately neutral until workload-matched data exists. The local scheduler
can provide a relative speed estimate for equivalent worker models. The circuit
penalty is advisory, never enforcement; calculated quota is local, not a balance.

## Diagnostics

- /admin/adaptive-routing and /admin/api/adaptive-routing (admin only)
- Read-only MCP adaptive_routing; system_status includes summary counters.
- Last 200 decisions are kept in process memory, max 24 displayed candidates per
  decision; no raw prompts, responses, credentials or arbitrary error messages.
- Actual first/last recorded attempts are evidence, not proof that the suggested
  alternative would have succeeded. No semantic quality feedback is fabricated.
- AIPROXY_ADAPTIVE_ROUTING_MODE=disabled disables collection on restart.

Future work: validate capability profiles, workload-matched cloud timing, optional
local classifier with a strict latency budget, application-supplied quality feedback
and guarded pilot activation. No active strategy or escalation is exposed yet.
