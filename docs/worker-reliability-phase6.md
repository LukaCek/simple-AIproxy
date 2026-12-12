# Worker reliability phase 6 — rollout checklist

The change set improves structured startup crash diagnostics, retry backoff,
idempotent Linux installation, update draining, rollback validation, Compose
setup and per-worker statistics. No resource caps are automatically raised.
Phase 7 adaptive resource management is out of scope.

## Deployment sequence

1. Require both PR workflows and native AMD64/ARM64 checks to pass. Use the
   isolated home-test or staging deployment before changing production.
2. Exercise installation twice with the same link, disconnect/reconnect,
   update during active inference (must defer/drain), a failed update and
   rollback, and a successful update with an inference probe. Verify identity,
   volumes, model files, and no duplicate inference. Verify that insufficient
   RAM produces a diagnostic, not a confirmed regression.
3. Deploy the proxy before enabling new host updater scripts. The new host
   updater defers safely if the proxy does not support drain leases. Existing
   Linux managed installations need the one-time updater repair command from
   Compute Nodes > Worker settings; old scripts do not self-upgrade.
4. Verify one managed worker first. Do not start a fleet-wide rollout until
   real requests succeed. Check the update outcome, same node ID, release,
   error events and active model.
5. Existing TrueNAS/Compose apps use host-managed updates. Preserve the app
   name/project and both persistent volumes. Do not mount the Docker socket,
   enable privileged mode or raise caps to hide model errors. Do not recreate
   the app with a fresh enrollment token. The local Docker healthcheck
   describes snapshot freshness, not inference readiness; Docker does not
   automatically restart solely on an unhealthy status. Existing unlabeled
   installations report unknown until explicitly configured.
6. Verify TrueNAS with the smallest appropriate approved model under its
   actual RAM limit; inspect exit/signal/cgroup OOM delta before drawing
   conclusions. SIGKILL alone does not establish an OOM cause. A cgroup OOM
   counter delta establishes an OOM kill in the group, not necessarily which
   process was killed.
7. Monitor errors and per-worker inference outcomes. Token totals include
   only successful attempts with recorded completion-token measurements,
   and are operational statistics, not billing or proof of client receipt.

## Boundaries

The host updater confirms the same worker identity and recent authenticated
connection. An installed, previously working active model is used as the
post-update inference baseline if available. If absent or inconclusive,
the result is updated_unverified, not verified success. Confirmed backend
regressions or connection failure trigger rollback. No remote arbitrary
shell commands are introduced. A manual platform update cannot be made
automatically safe by a container without host control.

Central diagnostics do not upload raw backend stderr or prompts; old
worker versions cannot emit the new detailed crash events. CI uses
synthetic failures and does not establish that a specific production
host's error has been fixed. A physical host can have limits or hardware
differences not reproduced on a GitHub runner.
