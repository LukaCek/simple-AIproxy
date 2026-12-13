# Self-updating Linux host updater (release 3)

The original listener held fd 9 after returning from check_update, causing
a later repair to report that an update was active even though the previous
check had finished. Image checks now run as independent short-lived processes;
all exits release the existing lock.

One-time adoption: use the normal enable-auto-updates.sh repair command after
the new proxy deployment is verified. For a held legacy lock, the helper
only stops the exact managed listener after validating its lock descriptor,
completed status, and idle sleep child twice, with the old shell briefly
paused. A genuinely active or unverifiable lock is never removed or forcibly
overridden. If migration fails after stopping the old listener, the helper
attempts to start the listener again. No worker container or volumes are
deleted, and no new privileges are granted.

The stable per-user bootstrap runs in the existing systemd listener and timer
units. The operator's one-time adoption pins the local HTTPS proxy origin;
the bootstrap checks only /compute/auto-update.sh, without redirects or
WSS-provided URLs. Release numbers must increase on every core script change.
Before activation it checks a bounded download, marker, monotonic release,
bash syntax, a side-effect-free version contract and a local Docker probe.
It installs atomically under the same lock as Docker updates, keeps a previous
copy, and can roll back an unconfirmed listener exit from the exact candidate digest.
A candidate must survive the 120-second startup interval before it can become
the fallback for a subsequent release.
The listener hands off only at an idle boundary between image checks.
Self-update failures retain the working script. Release 3+ status explicitly
reports the self-update supervisor and its last known refresh state.

This is trust in the operator's configured HTTPS proxy and deployment process,
not an independent signature or a guarantee against a compromised proxy.
A stable bootstrap handles ordinary future core changes automatically, but
future bootstrap protocol changes, host permission/network failures, broken
systemd/Docker, physical failures and late logic regressions can still require
local intervention. Standalone NAS Compose is still platform-managed.
