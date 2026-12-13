# Managed Linux worker lifecycle

The one-line installer is the normal entry point for AMD64 and ARM64 Linux
hosts with systemd. It validates prerequisites before enrollment, preserves
existing identities on a repeated installation link and installs the local
uninstaller together with the managed update supervisor. Arch/Omarchy,
Debian/Ubuntu and Fedora can bootstrap missing packages; other systemd
distributions with working Docker Compose v2 can use the same installer.
Non-systemd systems use standalone Compose or need a separately supported
host service manager. There is no claim of support for every Linux distro.

The host updater refreshes its own implementation from the fixed HTTPS
origin and updates only the dedicated worker image. A missing/stopped
container is recovered without re-enrolling only when the expected private
volumes remain. Manual teardown must use the uninstall helper, which stops
the host management first. Host OS and Docker upgrades, physical failures,
permissions and shared system components remain the host operator's domain.

## Removal
`simpleai-uninstall` previews the worker(s); specify a name when several
exist. `simpleai-uninstall NAME --purge` requires explicit interactive
confirmation. `simpleai-uninstall --all --purge --yes` is the explicit
noninteractive full cleanup of every managed worker on this user account.
It validates Compose and Docker labels, fences active inference, serializes
with updates, removes only the dedicated project and its private volumes,
and removes managed shortcuts/unit templates when the last worker is gone.
No docker system prune, no force image deletion, no removal of shared Docker
packages, groups or other system services. A running worker whose drain
cannot be confirmed is left intact. Stop/revoke an old offline enrollment
in Compute Nodes separately; local removal does not delete proxy history.

Standalone Compose (including TrueNAS) has no host updater installed by
design. Update or remove the app through its host platform.

The existing systemd units run a small stable local launcher. The bootstrap
supervisor and updater implementation are independently versioned and can
both be replaced atomically by the trusted same-origin release channel.
Only one host component may be pending at once; no image recreation while
an unconfirmed host release is pending. The launcher retains the previous
bootstrap and restores it if the candidate exits before confirmation.
The launcher is the deliberately stable recovery anchor; changes to its
interface or to host privileges still require special migration planning.
