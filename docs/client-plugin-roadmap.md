# SimpleAI Proxy client integrations: proposal only

## Goal

Offer reusable, versioned client integrations without keeping one-off copies in user projects. Prefer one integration per client, not one plugin per model or upstream provider. No implementation, npm publication, production change or application install is part of this proposal.

```mermaid
flowchart LR
  subgraph Clients
    OC[OpenCode]
    PC[Paperclip run]
    H[Hermes - later]
  end
  PC --> OC
  OC --> Proxy[SimpleAI Proxy]
  H --> Proxy
  Proxy --> Codex[Codex]
  Proxy --> Other[Other providers]
  Proxy -->|HTTP 429 and Retry-After| OC
  Proxy -->|same HTTP contract| H
```

The proxy determines when a route can be tried again; the client decides whether and when to retry. The proxy does not hold a connection open, schedule a replay, or re-send an answer that already started streaming. PR #108 owns generic forwarding for a standard upstream Retry-After; verify that dependency is deployed before using it. Provider-specific daily-quota detection or JSON retry hints are separate future proxy work, not part of this plugin.

## Phase 1 — OpenCode package

1. Inspect the installed OpenCode version and its retry-hook contract. Locate the exact SimpleAI Proxy provider ID and how the runtime loads plugins. Do not edit OpenCode source files.
2. Build one versioned package under `integrations/opencode/`, initially scoped to the user's SimpleAI Proxy provider and configured models/groups. Use the same handling for Astra, Luna or a smaller model when it is on an eligible proxy route; no hardcoded model list or model switching.
3. Accept HTTP 429 plus a valid standard Retry-After, including a delay in seconds or HTTP date. Use the error timestamp only as a documented compatibility fallback if the supported hook does not expose headers; do not infer a reset from an arbitrary error. Keep built-in retry behavior for other providers and missing or invalid hints. Confirm which retry settings the hook can actually override; no promise of extra attempts or continuation after closing the process.
4. Verify with a mock HTTP server: 429 then success; zero, invalid, brief and long delays; multiple configured groups; other providers unaffected; no replay after partial streaming. Simulate hours and days with a test clock, not a real quota.
5. Keep source in GitHub and publish separately only after review. Verify installation from the monorepo subdirectory or package registry on the installed OpenCode version. Pin an exact version in Paperclip. A supported release range for personal OpenCode is optional, after testing rollback. Never follow an unreviewed branch in production.

## Phase 2 — Paperclip and Hermes validation

1. Use the same OpenCode package under the Paperclip account and workspace. Verify config discovery inside the actual runner and whether its run timeout, cancellation, or heartbeat interrupts long waits.
2. If Paperclip ends a sleeping run, keep service-side resume as a separate proposal: record a waiting job and a verified retry time, and resume through Paperclip's scheduler with a duplicate-run guard. Do not implement this in the proxy or assume it works after a restart.
3. Before writing any Hermes adapter, test whether Hermes already respects the same Retry-After. If it does, no plugin is needed. If it does not, build a small Hermes integration for that same contract and validate it in its actual runner.

## Later, independently

Consider syncing supported reasoning variants into the OpenCode menu only after retry is stable. Keep that capability separate and optional. Start by checking what OpenCode already reads; do not generate or overwrite a user's config without an explicit, reversible workflow.
