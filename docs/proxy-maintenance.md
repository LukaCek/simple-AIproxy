# SimpleAI Proxy maintenance plan

## Goal and boundaries

Make common changes land in one place without changing the proxy's public behavior.
This is not a rewrite. Preserve provider ordering, group membership, model names,
API response schemas, request logging, queue limits, and stream lifetimes. No new
dependencies or settings. Do not deploy this maintenance PR until reviewed.

## Inventory and priority

| Area | Finding | Decision |
| --- | --- | --- |
| Chat failure handling | The buffered and streaming handlers separately choose and log the final response after routing is exhausted. | Extract this shared decision first; keep transports separate. |
| Worker recovery tests | The legacy listener integration test inspects Linux procfs metadata. Some sandboxes expose fdinfo but not the per-task children file. | Check the capability before starting the fixture process; leave production recovery guards intact. |
| Application startup | `full_entrypoint.py` registers extensions in a particular order; the base and production entrypoints share state. | Document the order; defer changing any registration until there are entrypoint contract tests. |
| Compute control plane | Queue admission, streaming and worker lifecycle coexist in a large module. | Defer splits; test queue admission, cancellation and reconnection before moving code. |

## Ordered implementation for this PR

1. **Establish the baseline.** Keep the dependency on PR #108 explicit: record the
   existing status, JSON shape, retry headers, and database log behavior for both
   chat transports. No provider calls outside fake test clients.
2. **Consolidate the terminal failure path.** Move first free-pool client error,
   unavailable pool, Codex quota, upstream Retry-After, queue errors, unsupported
   reasoning, and generic failure handling into one helper. Preserve their current
   priority. Keep attempts, retries before dispatch, transport errors, and already
   started streams in the calling handlers.
3. **Make the legacy worker test distinguish missing capabilities from failures.**
   Skip only if the required per-task children procfs entry is missing before the
   test spawns the listener. If the entry exists, continue to require the real
   flock, child process, and stop/refusal assertions. Do not weaken recovery code.
4. **Verify and prepare review.** Run lint and focused API, Codex, routing, compute
   and worker tests, then the full suite. Require green hosted checks on native
   Linux. Check the PR diff excludes #108 before merging: retarget to main after
   #108 lands, then rebase/rebuild the branch if GitHub still includes its diff.
   Keep the maintenance PR unmerged for review.

## Follow-up priorities, not changes in this PR

- Add entrypoint tests for registration order, production import, and the set of
  public API routes, then remove monkey-patched wiring one piece at a time.
- Consolidate routing preparation only after identical candidate ordering,
  fallback, authorization and cancellation behavior is captured in tests.
- Consider a small compute transport extraction only after a worker regression
  suite covers queue admission, lost connections and already-started streams.
  Avoid moving code that does not make the next feature safer or easier.
