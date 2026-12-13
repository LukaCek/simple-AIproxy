#!/usr/bin/env bash
# SimpleAI Managed Worker Updater v1
# SimpleAI updater release: 3
# Runs as the same unprivileged Linux user that installed the Compose worker.
# Docker socket is accessed ONLY by the host CLI, never mounted into a worker.
set -Eeuo pipefail
set +x
umask 077
UPDATER_RELEASE=3
# Stable, side-effect-free contract used by the local bootstrap.
if [[ "${1:-}" == "--self-check" && $# -eq 1 ]]; then
  printf '%s\n' "$UPDATER_RELEASE"
  exit 0
fi

die() { printf 'SimpleAI updater: %s\n' "$*" >&2; exit 1; }
log() { printf 'SimpleAI updater: %s\n' "$*"; }

root="$HOME/.local/share/simpleai-compute"
image="ghcr.io/lukacek/simple-aiproxy-worker:latest"
mode="${1:-}"
name="${2:-}"
[[ "$name" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$ ]] || die "Expected a valid worker name."
dir="$root/$name"
[[ -d "$dir" && ! -L "$dir" && -f "$dir/docker-compose.yml" ]] ||
  die "No installed worker at $dir"

# A user systemd manager started before usermod can have stale groups even
# when the installing shell can access Docker. Re-enter ONLY an existing,
# explicitly authorized local docker group. Never grant membership or sudo.
ensure_background_docker() {
  docker info >/dev/null 2>&1 && return 0
  if [[ "${SIMPLEAI_UPDATER_GROUP_REENTRY:-}" != 1 && -z "${DOCKER_HOST:-}" &&
        "$(stat -c %G /var/run/docker.sock 2>/dev/null || :)" == docker ]] &&
     command -v sg >/dev/null &&
     id -nG "$(id -un)" | tr ' ' '\n' | grep -qx docker; then
    export SIMPLEAI_UPDATER_GROUP_REENTRY=1
    local script_path command
    script_path="$(realpath -- "${BASH_SOURCE[0]}")" || die "Cannot resolve updater path."
    printf -v command 'exec bash %q %q %q' "$script_path" "$mode" "$name"
    exec sg docker -c "$command" </dev/null
  fi
  die "Background Docker access unavailable. Check daemon and account permissions; no privileges were changed."
}

# Keep host update status on the host even when the container is offline.
# The listener mirrors this bounded, secret-free snapshot into the existing
# /data volume. Neither side gets a Docker socket or arbitrary host commands.
sync_host_update_status() {
  [[ -s "$dir/.host-updater-status.json" ]] || return 0
  (cd "$dir" && docker compose exec -T compute-worker python -c '
import json, os, pathlib, sys
raw = sys.stdin.read(1025)
if not 0 < len(raw) <= 1024:
    raise SystemExit(2)
item = json.loads(raw)
if not isinstance(item, dict) or item.get("schema") != 1:
    raise SystemExit(2)
target = pathlib.Path("/data/host-updater-status.json")
temporary = target.with_suffix(".tmp")
fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="ascii") as out:
    json.dump(item, out, separators=(",", ":"))
os.replace(temporary, target)
' < "$dir/.host-updater-status.json" >/dev/null 2>&1) || :
}

report_host_update_status() {
  local result="${1:-heartbeat}" error="${2:-none}" source="${3:-host}"
  local listener=0 timer=0
  systemctl --user is-active --quiet "simpleai-compute-listener@$name.service" >/dev/null 2>&1 && listener=1 || :
  systemctl --user is-enabled --quiet "simpleai-compute-update@$name.timer" >/dev/null 2>&1 && timer=1 || :
  python3 - "$dir/.host-updater-status.json" "$result" "$error" "$source" "$listener" "$timer" "$UPDATER_RELEASE" "${SIMPLEAI_UPDATER_SUPERVISED:-0}" "${SIMPLEAI_BOOTSTRAP_RELEASE:-0}" "${SIMPLEAI_BOOTSTRAP_SUPERVISED:-0}" <<'PY' || :
import json, os, pathlib, sys, time
path = pathlib.Path(sys.argv[1])
result, error, source = sys.argv[2:5]
if result not in {"heartbeat", "checking", "up_to_date", "updated", "updated_unverified", "deferred",
                  "blocked", "rolled_back", "failed"}:
    raise SystemExit(2)
if error not in {"none", "registry_unavailable", "release_invalid",
                 "health_check_failed", "rollback_failed", "config_invalid", "drain_unavailable", "drain_timeout", "inference_unverified", "inference_check_failed"}:
    raise SystemExit(2)
if source not in {"proxy", "scheduled_or_manual", "host"}:
    raise SystemExit(2)
prior = {}
try:
    if path.stat().st_size <= 1024:
        prior = json.loads(path.read_text(encoding="ascii"))
except (OSError, ValueError, TypeError):
    pass
if not isinstance(prior, dict):
    prior = {}
now = int(time.time())
def past_timestamp(value):
    return value if type(value) is int and 0 <= value <= now + 3600 else 0
def known_choice(key, allowed, fallback):
    value = prior.get(key)
    return value if isinstance(value, str) and value in allowed else fallback
state = {
    "schema": 1, "implementation_revision": int(sys.argv[7]), "reported_at": now,
    "self_update_enabled": sys.argv[8] == "1" and sys.argv[10] == "1",
    "bootstrap_revision": int(sys.argv[9]) if sys.argv[9].isdigit() and len(sys.argv[9])<=6 else 0,
    "bootstrap_state": "current",
    "self_update_state": "not_configured",
    "listener_active": sys.argv[5] == "1",
    "timer_enabled": sys.argv[6] == "1",
    "last_check_at": past_timestamp(prior.get("last_check_at")),
    "last_success_at": past_timestamp(prior.get("last_success_at")),
    "last_failure_at": past_timestamp(prior.get("last_failure_at")),
    "last_result": known_choice("last_result", {
        "unknown", "checking", "up_to_date", "updated", "updated_unverified", "deferred",
        "blocked", "rolled_back", "failed"}, "unknown"),
    "last_error": known_choice("last_error", {
        "none", "registry_unavailable", "release_invalid",
        "health_check_failed", "rollback_failed", "config_invalid", "drain_unavailable", "drain_timeout", "inference_unverified", "inference_check_failed"}, "none"),
    "last_source": known_choice("last_source", {
        "proxy", "scheduled_or_manual", "host"}, "host"),
}
try:
    p = path.with_name(".updater-self-status")
    if p.stat().st_size <= 64:
        value = p.read_text(encoding="ascii").strip()
        if value in {"current", "installed", "download_failed", "rejected", "rolled_back", "deferred"}:
            state["self_update_state"] = value
except (OSError, UnicodeError):
    pass
try:
    p = path.with_name(".bootstrap-self-status")
    if p.stat().st_size <= 64:
        value = p.read_text(encoding="ascii").strip()
        if value in ("current", "installed", "rolled_back"):
            state["bootstrap_state"] = value
except (OSError, UnicodeError):
    pass
if result != "heartbeat":
    state.update(last_check_at=now, last_result=result,
                 last_error=error, last_source=source)
    if result in ("updated", "updated_unverified"):
        state["last_success_at"] = now
    if result in ("failed", "rolled_back"):
        state["last_failure_at"] = now
temporary = path.with_name(".host-updater-status." + str(os.getpid()) + ".tmp")
fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
try:
    with os.fdopen(fd, "w", encoding="ascii") as stream:
        json.dump(state, stream, separators=(",", ":"))
    os.replace(temporary, path)
finally:
    temporary.unlink(missing_ok=True)
PY
  sync_host_update_status
}

update_source() {
  if [[ "$mode" == "--listen" || "${SIMPLEAI_UPDATE_FROM_LISTENER:-0}" == 1 ]]; then printf 'proxy'; else printf 'scheduled_or_manual'; fi
}

check_service_image() {
  cd "$dir"
  docker compose config --format json |
    python3 -c 'import json,sys; cfg=json.load(sys.stdin); actual=cfg["services"]["compute-worker"]["image"]; assert actual=="ghcr.io/lukacek/simple-aiproxy-worker:latest", "Only production latest image can be auto-updated"' ||
      die "Refusing update: this is not a standard production Compute Worker."
}


# Optional one-time transition for pre-fix Auto Maximum installations.
# A new Docker cap changes model test eligibility but does not allocate RAM.
# This is explicit and never done during a scheduled image update.
migrate_auto_max() {
  [[ -f "$dir/.env" ]] || die "Missing existing worker .env."
  cd "$dir"
  local cid status started
  cid="$(docker compose ps -q compute-worker 2>/dev/null || :)"
  if [[ -n "$cid" ]]; then
    status="$(docker inspect --format '{{.State.Status}}' "$cid" 2>/dev/null || :)"
    if [[ "$status" == "running" ]] && ! worker_idle; then
      die "Worker is active; wait until it is idle before migrating its RAM limit."
    fi
  fi
  cp -p -- .env .env.before-auto-max
  if ! python3 - ".env" <<'PY'
from pathlib import Path
import math, os, sys

p = Path(sys.argv[1])
lines = p.read_text(encoding='utf-8').splitlines(keepends=True)
required = {"WORKER_MEMORY_LIMIT", "WORKER_CPU_LIMIT", "WORKER_THREADS"}
found = {line.split("=", 1)[0] for line in lines if "=" in line}
if not required <= found:
    raise SystemExit("Not an Auto installer .env; refusing to change Manual settings.")
gib = 1024 ** 3
with open("/proc/meminfo", encoding="ascii") as stream:
    total = next(int(line.split()[1]) * 1024 for line in stream
                 if line.startswith("MemTotal:"))
reserve = max(2 * gib, total * 0.15)
limit = math.floor(max(0, total - reserve) / gib * 4) / 4
if limit < 2:
    raise SystemExit("Not enough total host RAM to safely run Auto Maximum.")
cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
new = {"WORKER_MEMORY_LIMIT": f"{limit}g",
       "WORKER_CPU_LIMIT": str(float(cpus)),
       "WORKER_THREADS": str(cpus)}
out = []
for line in lines:
    key = line.split("=", 1)[0]
    out.append(f"{key}={new[key]}\n" if key in new else line)
tmp = p.with_name(".env.auto-max.tmp")
fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as stream:
    stream.writelines(out)
os.replace(tmp, p)
print(f"Auto Maximum: {limit} GiB Docker ceiling on {total/gib:.2f} GiB host RAM; "
      f"{cpus} CPU cores")
PY
  then
    cp -p -- .env.before-auto-max .env
    rm -f -- .env.before-auto-max
    die "Unable to calculate Auto Maximum."
  fi
  started="$(date +%s)"
  if docker compose config --quiet &&
     docker compose up -d --no-build --no-deps --force-recreate --pull never compute-worker &&
     wait_connected "$started"; then
    rm -f -- .env.before-auto-max
    log "New resource limit active; original worker identity and model volumes retained."
    return 0
  fi
  log "RAM migration failed; restoring previous Compose settings."
  cp -p -- .env.before-auto-max .env
  rm -f -- .env.before-auto-max
  started="$(date +%s)"
  docker compose up -d --no-build --no-deps --force-recreate --pull never compute-worker ||
    die "Could not restore original worker container; check Compose logs."
  wait_connected "$started" ||
    die "Original RAM limit restored, but worker not connected. Check Docker logs."
  die "Auto Maximum migration rolled back; original RAM limit is restored."
}

install_timer() {
  [[ $# -eq 1 || $# -eq 2 ]] || die "Usage: updater --install WORKER_NAME https://YOUR_PROXY"
  local origin="$1"
  [[ "$origin" =~ ^https://[A-Za-z0-9.-]+(:[0-9]{1,5})?$ ]] ||
    die "Installer endpoint must be a trusted public HTTPS origin."
  command -v systemctl >/dev/null && command -v loginctl >/dev/null ||
    die "Automatic updates require systemd and loginctl."
  command -v docker >/dev/null && command -v flock >/dev/null &&
    command -v python3 >/dev/null && command -v curl >/dev/null ||
    die "Automatic updates require Docker, flock, Python 3 and curl."
  docker info >/dev/null 2>&1 || die "Cannot contact the host Docker daemon."
  check_service_image
  # The old listener may be replacing a container. Do not stop it mid-update.
  # The installer has already released its own installation lock here.
  exec 8>"$dir/.update.lock"
  flock -n 8 || die "An update is active; retry updater repair after it finishes."
  if [[ "${2:-}" == "--recalculate-auto-max" ]]; then
    migrate_auto_max
  fi

  local dest="$dir/auto-update.sh" tmp bootstrap_tmp origin_tmp launcher_tmp
  local bootstrap="$dir/updater-bootstrap.sh" origin_file="$dir/.updater-origin" launcher="$dir/updater-launcher.sh"
  [[ -f "$dir/.env" && ! -L "$dir/.env" ]] || die "Missing local worker .env."
  [[ "$(sed -n 's/^SIMPLEAI_PROXY_URL=//p' "$dir/.env")" == "$origin" ]] ||
    die "Updater origin does not match the locally configured proxy."
  [[ ! -L "$dest" && ! -L "$bootstrap" && ! -L "$origin_file" && ! -L "$launcher" ]] ||
    die "Refusing symlinked updater files."
  if [[ -e "$origin_file" && "$(cat "$origin_file")" != "$origin" ]]; then
    die "Existing updater is pinned to a different origin."
  fi
  if [[ -e "$launcher" ]] && { [[ ! -f "$launcher" ]] ||
       ! grep -Fxq '# SimpleAI stable host launcher v1' "$launcher"; }; then
    die "Existing unmanaged launcher will not be overwritten."
  fi
  if [[ -e "$bootstrap" ]] && { [[ ! -f "$bootstrap" ]] ||
       ! grep -Fxq '# SimpleAI stable updater bootstrap v1' "$bootstrap"; }; then
    die "Existing unmanaged bootstrap will not be overwritten."
  fi
  if [[ -e "$dest" && ! -f "$dest" ]] ||
      { [[ -f "$dest" ]] && ! grep -Fq '# SimpleAI Managed Worker Updater v1' "$dest"; }; then
    die "Existing unmanaged updater will not be overwritten: $dest"
  fi
  tmp="$(mktemp "$dir/.auto-update.XXXXXXXX")"
  trap 'rm -f -- "$tmp"' EXIT
  curl -q -fsS --proto '=https' --connect-timeout 10 --max-time 45 --max-filesize 262144 \
    "$origin/compute/auto-update.sh" -o "$tmp" ||
    die "Unable to fetch the trusted HTTPS proxy's auto-update helper."
  head -n 5 "$tmp" | grep -Fq '# SimpleAI Managed Worker Updater v1' ||
    die "Proxy returned an unexpected updater file."
  bash -n "$tmp" || die "Downloaded updater failed bash syntax validation."
  [[ "$(bash "$tmp" --self-check)" == "$UPDATER_RELEASE" ]] ||
    die "Downloaded updater has an incompatible release contract."
  bootstrap_tmp="$(mktemp "$dir/.updater-bootstrap.XXXXXXXX")"
  origin_tmp="$(mktemp "$dir/.updater-origin.XXXXXXXX")"
  launcher_tmp="$(mktemp "$dir/.updater-launcher.XXXXXXXX")"
  trap 'rm -f -- "$tmp" "$bootstrap_tmp" "$origin_tmp" "$launcher_tmp"' EXIT
  curl -q -fsS --proto '=https' --connect-timeout 10 --max-time 45 --max-filesize 262144 \
    "$origin/compute/updater-bootstrap.sh" -o "$bootstrap_tmp" ||
    die "Unable to download the trusted updater bootstrap."
  head -n 5 "$bootstrap_tmp" | grep -Fxq '# SimpleAI stable updater bootstrap v1' ||
    die "Invalid bootstrap response."
  bash -n "$bootstrap_tmp" || die "Invalid bootstrap syntax."
  [[ "$(bash "$bootstrap_tmp" --self-check)" =~ ^[1-9][0-9]{0,5}$ ]] ||
    die "Invalid bootstrap release contract."
  curl -q -fsS --proto '=https' --connect-timeout 10 --max-time 45 --max-filesize 262144 \
    "$origin/compute/updater-launcher.sh" -o "$launcher_tmp" ||
    die "Unable to download the trusted updater launcher."
  head -n 5 "$launcher_tmp" | grep -Fxq '# SimpleAI stable host launcher v1' &&
    bash -n "$launcher_tmp" || die "Invalid launcher response."
  printf '%s\n' "$origin" > "$origin_tmp"
  chmod 700 "$tmp" "$bootstrap_tmp" "$launcher_tmp"
  chmod 600 "$origin_tmp"
  mv -f -- "$origin_tmp" "$origin_file"
  mv -f -- "$bootstrap_tmp" "$bootstrap"
  mv -f -- "$launcher_tmp" "$launcher"
  mv -f -- "$tmp" "$dest"
  trap - EXIT

  local uninstall="$HOME/.local/bin/simpleai-uninstall" uninstall_tmp
  mkdir -p -- "$HOME/.local/bin"
  if [[ ! -e "$uninstall" && ! -L "$uninstall" ]] ||
     { [[ -f "$uninstall" && ! -L "$uninstall" ]] && grep -Fxq '# SimpleAI managed worker uninstall v1' "$uninstall"; }; then
    uninstall_tmp="$(mktemp "$HOME/.local/bin/.simpleai-uninstall.XXXXXXXX")"
    if curl -q -fsS --proto '=https' --connect-timeout 10 --max-time 45 --max-filesize 262144 \
         "$origin/compute/uninstall.sh" -o "$uninstall_tmp" &&
       head -n 5 "$uninstall_tmp" | grep -Fxq '# SimpleAI managed worker uninstall v1' &&
       bash -n "$uninstall_tmp"; then
      chmod 700 "$uninstall_tmp"
      mv -f -- "$uninstall_tmp" "$uninstall"
    else
      rm -f -- "$uninstall_tmp"
      die "Could not install the verified local uninstall helper."
    fi
  else
    die "Existing unmanaged uninstall command will not be overwritten."
  fi

  local units="$HOME/.config/systemd/user"
  mkdir -p -- "$units"
  if [[ -f "$units/simpleai-compute-update@.service" ]] &&
     ! grep -Fq '# SimpleAI Managed Worker Updater v1' "$units/simpleai-compute-update@.service"; then
    die "Existing unmanaged service unit will not be overwritten."
  fi
  if [[ -f "$units/simpleai-compute-update@.timer" ]] &&
     ! grep -Fq '# SimpleAI Managed Worker Updater v1' "$units/simpleai-compute-update@.timer"; then
    die "Existing unmanaged timer unit will not be overwritten."
  fi
  if [[ -f "$units/simpleai-compute-listener@.service" ]] &&
     ! grep -Fq '# SimpleAI Managed Worker Updater v1' "$units/simpleai-compute-listener@.service"; then
    die "Existing unmanaged listener unit will not be overwritten."
  fi
  cat > "$units/simpleai-compute-update@.service" <<'UNIT'
# SimpleAI Managed Worker Updater v1
[Unit]
Description=SimpleAI Compute Worker %i: update from GHCR if safe
[Service]
Type=oneshot
ExecStart=%h/.local/share/simpleai-compute/%i/updater-launcher.sh --check %i
TimeoutStartSec=30min
Nice=10
IOSchedulingClass=idle
UNIT
  cat > "$units/simpleai-compute-update@.timer" <<'UNIT'
# SimpleAI Managed Worker Updater v1
[Unit]
Description=SimpleAI Compute Worker %i: scheduled auto-update
[Timer]
OnCalendar=*-*-* 03,09,15,21:00:00
RandomizedDelaySec=30min
Persistent=true
[Install]
WantedBy=timers.target
UNIT
  cat > "$units/simpleai-compute-listener@.service" <<'UNIT'
# SimpleAI Managed Worker Updater v1
[Unit]
Description=SimpleAI Compute Worker %i: listen for proxy release notices
[Service]
Type=simple
ExecStart=%h/.local/share/simpleai-compute/%i/updater-launcher.sh --listen %i
Restart=always
RestartSec=20
Nice=10
IOSchedulingClass=idle
[Install]
WantedBy=default.target
UNIT

  # --user timers must continue running after the SSH session closes.
  # One-time sudo only enables lingering for THIS Linux account; the updater
  # itself never runs as root.
  local user linger
  user="$(id -un)"
  linger="$(loginctl show-user "$user" -p Linger --value 2>/dev/null || :)"
  if [[ "$linger" != "yes" ]]; then
    [[ -r /dev/tty && -w /dev/tty ]] ||
      die "One-time approval required: run 'sudo loginctl enable-linger $user' then retry setup."
    command -v sudo >/dev/null ||
      die "sudo required to enable user timers after logout."
    log "One-time sudo approval may be requested to keep updates active after logout."
    sudo loginctl enable-linger "$user" </dev/tty ||
      die "Could not enable lingering; background timer has NOT been enabled."
  fi

  systemctl --user daemon-reload ||
    die "Unable to connect to systemd user manager."
  # Verify the actual background execution environment, not the current
  # interactive shell (which can have a different effective docker group).
  command -v systemd-run >/dev/null || die "systemd-run is required to verify unattended Docker access."
  systemd-run --user --wait --collect --quiet /bin/bash "$launcher" --probe "$name" ||
    die "Background Docker check failed. If Docker membership was just granted and sg is unavailable, log out/in once or reboot, then run the repair command. Worker identity is preserved."
  systemctl --user enable --now "simpleai-compute-update@$name.timer" ||
    die "Timer could not be enabled. Check 'systemctl --user status simpleai-compute-update@$name.timer'."
  systemctl --user is-active --quiet "simpleai-compute-update@$name.timer" ||
    die "Timer is not active."
  systemctl --user enable --now "simpleai-compute-listener@$name.service" ||
    die "Proxy-driven listener not enabled; backup timer remains active."
  # enable --now leaves an already running listener on its OLD script. Restart
  # only the host listener (not Docker or inference) after safe re-adoption.
  systemctl --user restart "simpleai-compute-listener@$name.service" ||
    die "Updated host listener could not restart; backup timer remains active."
  systemctl --user is-active --quiet "simpleai-compute-listener@$name.service" ||
    die "Proxy-driven listener is not active; backup timer remains active."
  log "Automatic updates enabled for $name: proxy release listener and four daily backup checks."
  log "Status: systemctl --user status simpleai-compute-listener@$name.service"
  log "Backup: systemctl --user status simpleai-compute-update@$name.timer"
  report_host_update_status heartbeat none host
  flock -u 8
  exec 8>&-
}

worker_idle() {
  timeout 10s docker compose exec -T compute-worker python -c '
import json, time
from pathlib import Path
s=json.loads(Path("/data/worker-runtime-status.json").read_text())
assert 0 <= time.time() - s.get("updated_at", 0) <= 30
assert s.get("phase") in ("idle", "disconnected", "connecting")
assert not s.get("models", {}).get("busy", True)
assert s.get("models", {}).get("prefetch_pending", 0) == 0
assert s.get("models", {}).get("running_tasks", 0) == 0
' >/dev/null 2>&1
}

worker_identity() {
  timeout 10s docker compose exec -T compute-worker python -c '
import json, pathlib, re
node = json.loads(pathlib.Path("/data/identity.json").read_text())["node_id"]
assert isinstance(node, str) and re.fullmatch(r"[0-9a-f]{32}", node)
print(node)
' 2>/dev/null
}

# The updater uses only the existing worker identity. No administrator key,
# host command protocol or new privilege is introduced. Secrets never leave
# the protected TLS request body or appear in arguments/output.
worker_drain_request() {
  timeout 15s docker compose exec -T compute-worker python -c '
import json, os, pathlib, sys, urllib.request
from urllib.parse import urlsplit
identity = json.loads(pathlib.Path("/data/identity.json").read_text())
origin = os.environ["SIMPLEAI_PROXY_URL"].rstrip("/")
parsed = urlsplit(origin)
assert parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password
assert not parsed.query and not parsed.fragment and not parsed.path
body = {k: identity[k] for k in ("node_id", "node_secret")}
body.update(lease=sys.argv[1], action=sys.argv[2])
request = urllib.request.Request(origin + "/compute/update-drain",
    data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST")
with urllib.request.urlopen(request, timeout=10) as response:
    reply = json.load(response)
if sys.argv[2] == "release":
    assert reply.get("draining") is False
    print("released")
else:
    assert reply.get("draining") is True
    assert type(reply.get("drained")) is bool
    print("drained" if reply["drained"] else "waiting")
' "$1" "$2" 2>/dev/null
}

release_worker_drain() {
  [[ -n "${1:-}" ]] || return 0
  if [[ "$(worker_drain_request "$1" release || :)" != "released" ]]; then
    log "Drain release not confirmed; bounded proxy lease will expire automatically."
  fi
}

worker_connected_since() {
  timeout 10s docker compose exec -T compute-worker python -c '
import json, pathlib, sys, time
p=pathlib.Path("/data/worker-runtime-status.json")
s=json.loads(p.read_text())
identity = json.loads(pathlib.Path("/data/identity.json").read_text())
assert identity.get("node_id") and (not sys.argv[2] or identity["node_id"] == sys.argv[2])
assert s.get("connected") is True
assert s.get("updated_at", 0) >= float(sys.argv[1])
assert 0 <= time.time() - s["updated_at"] <= 30
import os
revision = os.getenv("WORKER_BUILD_REVISION", "")
assert not revision or s.get("hardware", {}).get("build_revision") == revision
' "$1" "${2:-}" >/dev/null 2>&1
}

wait_connected() {
  local started="$1" deadline=$((SECONDS+180))
  for _ in $(seq 1 36); do
    if worker_connected_since "$started" "${2:-}"; then return 0; fi
    if (( SECONDS >= deadline )); then break; fi
    sleep 5
  done
  return 1
}

worker_probe_model() {
  timeout 10s docker compose exec -T compute-worker python -c '
import json, pathlib, re
models = json.loads(pathlib.Path("/data/worker-runtime-status.json").read_text())["models"]
mid = models.get("active")
if (models.get("ready") is True and isinstance(mid, str)
        and re.fullmatch(r"[a-z][a-z0-9._-]{1,63}", mid)
        and models.get("capabilities", {}).get(mid, {}).get("status") == "supported"):
    print(mid)
' 2>/dev/null || :
}

worker_probe_request() {
  timeout 10s docker compose exec -T compute-worker python -c '
import json, pathlib, sys, time
from compute_worker_snapshot import write_snapshot
write_snapshot(pathlib.Path("/data/update-probe-request.json"),
    {"schema": 1, "id": sys.argv[1], "model": sys.argv[2], "expires_at": int(time.time()) + 240})
' "$1" "$2" >/dev/null 2>&1
}

worker_probe_result() {
  timeout 10s docker compose exec -T compute-worker python -c '
import json, pathlib, sys
p = pathlib.Path("/data/update-probe-result.json")
if p.is_file() and p.stat().st_size <= 1024:
    result = json.loads(p.read_text())
    if result.get("id") == sys.argv[1] and result.get("status") in ("passed", "failed", "inconclusive"):
        print(result["status"])
' "$1" 2>/dev/null || :
}

clear_worker_probe() {
  timeout 10s docker compose exec -T compute-worker python -c '
import json, pathlib, sys
p = pathlib.Path("/data/update-probe-request.json")
try:
    if json.loads(p.read_text()).get("id") == sys.argv[1]:
        p.unlink()
except (OSError, ValueError, TypeError):
    pass
' "$1" >/dev/null 2>&1 || :
}

run_worker_probe() {
  local probe_id="$1" model="$2" outcome='' deadline=$((SECONDS+180))
  if [[ -z "$probe_id" || -z "$model" ]] || ! worker_probe_request "$probe_id" "$model"; then
    printf 'inconclusive'
    return 0
  fi
  for _ in $(seq 1 36); do
    outcome="$(worker_probe_result "$probe_id")"
    case "$outcome" in passed|failed|inconclusive) break;; esac
    if (( SECONDS >= deadline )); then break; fi
    sleep 5
  done
  clear_worker_probe "$probe_id"
  case "$outcome" in passed|failed) printf '%s' "$outcome";; *) printf 'inconclusive';; esac
}

# A subshell releases the descriptor on every return/error, including
# no-op, busy, rollback and listener-triggered checks.
check_update() (
  [[ $# -eq 0 ]] || die "Usage: updater --check WORKER_NAME"
  command -v flock >/dev/null || die "flock missing."
  command -v timeout >/dev/null || die "timeout missing."
  check_service_image
  cd "$dir"
  exec 9>"$dir/.update.lock"
  flock -n 9 || { log "Another check is running; skipped."; return 0; }
  [[ -f "$dir/docker-compose.yml" && ! -L "$dir/docker-compose.yml" ]] || die "Worker installation removed."
  report_host_update_status checking none "$(update_source)"
  local cid old new started rollback_tag status expected_identity='' lease='' reply=''
  local baseline_model='' probe_outcome='inconclusive' failure_reason='health_check_failed'
  cid="$(docker compose ps -a -q compute-worker)" ||
    { report_host_update_status failed config_invalid "$(update_source)"; die "Cannot inspect local worker."; }
  old=''
  if [[ -n "$cid" ]]; then
    old="$(docker inspect --format '{{.Image}}' "$cid" 2>/dev/null || :)"
    status="$(docker inspect --format '{{.State.Status}}' "$cid" 2>/dev/null || :)"
    if [[ "$status" == "running" ]] && ! worker_idle; then
      log "Worker is active or has unknown status; defer update."
      report_host_update_status deferred none "$(update_source)"
      return 0
    fi
  fi
  if [[ -z "$cid" ]]; then
    local project="simpleai-node-${name,,}" volume
    for volume in worker-data worker-models; do
      [[ "$(docker volume inspect --format '{{index .Labels "com.docker.compose.project"}}/{{index .Labels "com.docker.compose.volume"}}' "${project}_$volume" 2>/dev/null || :)" == "$project/$volume" ]] ||
        { report_host_update_status blocked config_invalid "$(update_source)"; die "Missing owned worker volume; refusing automatic recreation."; }
    done
  fi
  [[ -n "$old" ]] || old="$(docker image inspect --format '{{.Id}}' "$image" 2>/dev/null || :)"

  # GHCR is the trusted release channel. No shell commands or scripts from
  # model responses or proxy-side WSS messages can trigger Docker updates.
  docker pull --quiet "$image" >/dev/null || {
    report_host_update_status failed registry_unavailable "$(update_source)"
    die "Registry unavailable; keeping current worker."
  }
  new="$(docker image inspect --format '{{.Id}}' "$image")"
  [[ -n "$new" ]] || {
    report_host_update_status failed release_invalid "$(update_source)"
    die "Pulled release has no image ID."
  }
  if [[ "$new" == "$old" ]]; then
    if [[ "${status:-}" != running ]]; then
      # Never create a replacement enrollment or new model volume after
      # accidental data deletion. Only recover this dedicated project.
      started="$(date +%s)"
      if timeout 90s docker compose up -d --no-build --no-deps --pull never compute-worker &&
         wait_connected "$started"; then
        log "Recovered stopped or missing worker with its existing volumes."
        report_host_update_status updated_unverified inference_unverified "$(update_source)"
        return 0
      fi
      report_host_update_status failed health_check_failed "$(update_source)"
      die "Worker recovery failed; existing volumes retained."
    fi
    log "Already current: $new"
    report_host_update_status up_to_date none "$(update_source)"
    return 0
  fi
  if [[ -s "$dir/.update-rejected-image" ]] &&
     [[ "$new" == "$(cat "$dir/.update-rejected-image")" ]]; then
    [[ -z "$old" ]] || docker image tag "$old" "$image"
    log "Previously failed image still published; waiting for a newer release."
    report_host_update_status blocked health_check_failed "$(update_source)"
    return 0
  fi

  # Fence the proxy's scheduler before the final idle observation. A fresh
  # local snapshot alone cannot rule out a newly reserved request.
  if [[ -n "$cid" && "$status" == "running" ]]; then
    expected_identity="$(worker_identity || :)"
    if [[ ! "$expected_identity" =~ ^[0-9a-f]{32}$ ]]; then
      [[ -z "$old" ]] || docker image tag "$old" "$image"
      log "Worker identity could not be verified; defer upgrade."
      report_host_update_status deferred drain_unavailable "$(update_source)"
      return 0
    fi
    lease="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
    for _ in $(seq 1 24); do
      reply="$(worker_drain_request "$lease" acquire || :)"
      if [[ "$reply" == "drained" ]] && worker_idle; then break; fi
      if [[ "$reply" != "drained" && "$reply" != "waiting" ]]; then
        release_worker_drain "$lease"
        [[ -z "$old" ]] || docker image tag "$old" "$image"
        log "Proxy drain unavailable; defer upgrade without recreating the worker."
        report_host_update_status deferred drain_unavailable "$(update_source)"
        return 0
      fi
      sleep 5
    done
    # Renew the bounded lease immediately before touching Docker and check
    # the local process after all admitted work is known to have drained.
    if [[ "$(worker_drain_request "$lease" acquire || :)" != "drained" ]] || ! worker_idle; then
      release_worker_drain "$lease"
      [[ -z "$old" ]] || docker image tag "$old" "$image"
      log "Worker did not drain before the deadline; defer upgrade."
      report_host_update_status deferred drain_timeout "$(update_source)"
      return 0
    fi
  fi
  if [[ -n "$lease" ]]; then baseline_model="$(worker_probe_model)"; fi
  rollback_tag="simpleai-compute-rollback:${name,,}"
  if [[ -n "$old" ]] && ! docker image tag "$old" "$rollback_tag"; then
    release_worker_drain "$lease"
    report_host_update_status failed release_invalid "$(update_source)"
    die "Cannot pin previous image; refusing upgrade without rollback."
  fi
  log "New release detected: $new. Recreating only worker $name."
  started="$(date +%s)"
  if timeout --kill-after=5s 90s docker compose up -d --no-build --no-deps --force-recreate --pull never compute-worker &&
     wait_connected "$started" "$expected_identity"; then
    if [[ -n "$baseline_model" ]]; then
      probe_outcome="$(run_worker_probe "$lease" "$baseline_model")"
    fi
    if [[ "$probe_outcome" != "failed" ]]; then
      rm -f -- "$dir/.update-rejected-image"
      release_worker_drain "$lease"
      if [[ "$probe_outcome" == "passed" ]]; then
        log "Updated successfully; same identity, fresh connection and inference self-test verified."
        report_host_update_status updated none "$(update_source)"
      else
        log "Updated successfully at transport level; inference remains unverified (no baseline or inconclusive test)."
        report_host_update_status updated_unverified inference_unverified "$(update_source)"
      fi
      return 0
    fi
    failure_reason='inference_check_failed'
    log "Previously working model failed the post-update backend probe; rolling back."
  fi
  printf '%s\n' "$new" > "$dir/.update-rejected-image"
  chmod 600 "$dir/.update-rejected-image"
  if [[ -n "$old" ]]; then
    log "New release failed health check; rolling back."
    docker image tag "$old" "$image"
    started="$(date +%s)"
    timeout --kill-after=5s 90s docker compose up -d --no-build --no-deps --force-recreate --pull never compute-worker || {
      report_host_update_status failed rollback_failed "$(update_source)"
      die "Rollback container recreation failed. Check Docker logs."
    }
    wait_connected "$started" "$expected_identity" || {
      report_host_update_status failed rollback_failed "$(update_source)"
      die "Old worker restored but not connected. Inspect logs; new image blocked."
    }
    release_worker_drain "$lease"
    log "Rollback successful; failed release will not be retried until its digest changes."
    report_host_update_status rolled_back "$failure_reason" "$(update_source)"
  else
    report_host_update_status failed "$failure_reason" "$(update_source)"
    die "First release failed; no previous image available for rollback."
  fi
)

# The host listener only consumes a fixed SHA marker from the authenticated
# worker WSS session. It never executes proxy-supplied commands, scripts or
# download URLs. Docker always pulls from the hard-coded GHCR image.
read_update_notice() {
  docker compose exec -T compute-worker python -c '
import json, re
from pathlib import Path
p = Path("/data/host-update-request.json")
if p.is_file() and p.stat().st_size <= 256:
    try:
        value = json.loads(p.read_text(encoding="ascii")).get("revision")
        if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value):
            print(value)
    except (OSError, ValueError, TypeError):
        pass
' 2>/dev/null || :
}

worker_revision() {
  docker compose exec -T compute-worker python -c '
import os
print(os.getenv("WORKER_BUILD_REVISION", ""))
' 2>/dev/null || :
}

ack_update_notice() {
  docker compose exec -T compute-worker python -c '
import json, pathlib, sys
p = pathlib.Path("/data/host-update-request.json")
try:
    if json.loads(p.read_text(encoding="ascii")).get("revision") == sys.argv[1]:
        p.unlink()
except (OSError, ValueError, TypeError):
    pass
' "$1" >/dev/null 2>&1 || :
}

listen_update_requests() {
  [[ $# -eq 0 ]] || die "Usage: updater --listen WORKER_NAME"
  check_service_image
  cd "$dir"
  local target installed now previous_attempt='' attempted_at=0 last_report=0
  local listener_started="$SECONDS" last_recovery=0
  log "Host listener started. Waiting for authenticated proxy release notices."
  while true; do
    # Refresh the executable only at a safe boundary, before entering any
    # image update. The stable parent supervises the new implementation.
    if [[ "${SIMPLEAI_UPDATER_SUPERVISED:-0}" == 1 ]]; then
      bash "$dir/updater-bootstrap.sh" --refresh "$name" || :
      if [[ "${SIMPLEAI_BOOTSTRAP_SUPERVISED:-0}" == 1 ]]; then
        local boot_release
        boot_release="$(sed -n 's/^# SimpleAI bootstrap release: \([0-9][0-9]*\)$/\1/p' "$dir/updater-bootstrap.sh" | head -n 1)"
        if [[ "$boot_release" =~ ^[1-9][0-9]{0,5}$ && "$boot_release" != "${SIMPLEAI_BOOTSTRAP_RELEASE:-}" ]]; then
          log "Bootstrap changed; safe supervisor handoff."
          return 76
        fi
        if (( SECONDS - listener_started >= 120 )) && [[ -f "$dir/.bootstrap-pending" ]]; then
          bash "$dir/updater-bootstrap.sh" --confirm-bootstrap "$name" "$SIMPLEAI_BOOTSTRAP_RELEASE" || :
        fi
      fi
      local installed_release
      installed_release="$(sed -n 's/^# SimpleAI updater release: \([0-9][0-9]*\)$/\1/p' "$dir/auto-update.sh" | head -n 1)"
      if [[ "$installed_release" =~ ^[0-9]{1,6}$ && "$installed_release" != "$UPDATER_RELEASE" ]]; then
        log "Host updater release changed; restarting only the updater."
        return 75
      fi
      # Accept a candidate only after surviving the listener startup interval.
      if (( SECONDS - listener_started >= 120 )) && [[ -f "$dir/.updater-pending" ]]; then
        bash "$dir/updater-bootstrap.sh" --confirm "$name" "$UPDATER_RELEASE" || :
      fi
    fi
    now="$(date +%s)"
    if (( now - last_report >= 60 )); then
      report_host_update_status heartbeat none host
      last_report="$now"
    fi
    # Do not let an unconfirmed candidate recreate a Docker container.
    if [[ "${SIMPLEAI_UPDATER_SUPERVISED:-0}" == 1 &&
          ( -f "$dir/.updater-pending" || -f "$dir/.bootstrap-pending" ) ]]; then
      sleep 20
      continue
    fi
    if [[ -z "$(worker_revision)" ]] && (( now - last_recovery >= 900 )); then
      last_recovery="$now"
      log "Worker not running or unreachable; checking safe recovery."
      SIMPLEAI_UPDATE_FROM_LISTENER=1 bash "${BASH_SOURCE[0]}" --check "$name" || :
    fi
    target="$(read_update_notice)"
    if [[ "$target" =~ ^[0-9a-f]{40}$ ]]; then
      installed="$(worker_revision)"
      if [[ "$target" == "$installed" ]]; then
        ack_update_notice "$target"
        previous_attempt=''
      else
        now="$(date +%s)"
        # A running inference may defer a check; retry in two minutes rather
        # than spinning, and leave the six-hour timer as a final fallback.
        if [[ "$target" != "$previous_attempt" ]] || (( now - attempted_at >= 120 )); then
          previous_attempt="$target"
          attempted_at="$now"
          if ! SIMPLEAI_UPDATE_FROM_LISTENER=1 bash "${BASH_SOURCE[0]}" --check "$name"; then
            log "Update check failed; backup timer and listener will retry."
          fi
          if [[ "$(worker_revision)" == "$target" ]]; then
            ack_update_notice "$target"
            previous_attempt=''
          fi
        fi
      fi
    fi
    sleep 20
  done
}

case "$mode" in
  --install)
    [[ $# -eq 3 || $# -eq 4 ]] ||
      die "Usage: updater --install WORKER_NAME https://YOUR_PROXY [--recalculate-auto-max]"
    [[ $# -ne 4 || "$4" == "--recalculate-auto-max" ]] ||
      die "Unknown install option."
    install_timer "$3" "${4:-}"
    ;;
  --probe)
    [[ $# -eq 2 ]] || die "Usage: updater --probe WORKER_NAME"
    ensure_background_docker
    check_service_image
    log "Background Docker access verified."
    ;;
  --check)
    [[ $# -eq 2 ]] || die "Usage: updater --check WORKER_NAME"
    ensure_background_docker
    check_update
    ;;
  --status)
    [[ $# -eq 2 ]] || die "Usage: updater --status WORKER_NAME"
    systemctl --user status "simpleai-compute-listener@$name.service" --no-pager || :
    systemctl --user status "simpleai-compute-update@$name.timer" --no-pager
    ;;
  --listen)
    [[ $# -eq 2 ]] || die "Usage: updater --listen WORKER_NAME"
    ensure_background_docker
    listen_update_requests
    ;;
  *) die "Usage: updater --install WORKER_NAME https://YOUR_PROXY | --check WORKER_NAME | --status WORKER_NAME" ;;
esac
