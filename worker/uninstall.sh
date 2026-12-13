#!/usr/bin/env bash
# SimpleAI managed worker uninstall v1
# SimpleAI uninstaller release: 2
# Operates only on this user's dedicated, generated worker project.
set -Eeuo pipefail
set +x
umask 077
die() { printf 'SimpleAI uninstall: %s\n' "$*" >&2; exit 1; }
usage() {
  printf '%s\n' 'Usage: simpleai-uninstall [WORKER_NAME|--all] [--purge] [--yes] [--offline]' \
    'Without --purge: list what would be removed, no changes.' \
    '--purge: remove worker container, private volumes (identity + models), and managed host files.' \
    '--yes: explicit non-interactive confirmation; use only with --purge.' \
    '--offline: only after removing/revoking this worker in the proxy; local stop may interrupt work.' \
    'Docker, shared images, system packages, user group access and other apps are preserved.'
}
name='' all=0 purge=0 yes=0 offline=0
for arg in "$@"; do
  case "$arg" in
    --help|-h) usage; exit 0 ;;
    --all) all=1 ;;
    --purge) purge=1 ;;
    --yes) yes=1 ;;
    --offline) offline=1 ;;
    *) [[ -z "$name" && "$arg" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$ ]] || die 'Invalid worker name or option.'
       name="$arg" ;;
  esac
done
[[ "$all" == 0 || -z "$name" ]] || die 'Choose one name or --all.'
[[ "$yes" == 0 || "$purge" == 1 ]] || die '--yes requires --purge.'
[[ "$offline" == 0 || ( "$purge" == 1 && "$all" == 0 ) ]] ||
  die '--offline requires --purge for one selected worker, not --all.'
[[ -z "${DOCKER_HOST:-}" && -z "${COMPOSE_FILE:-}" && -z "${COMPOSE_PROJECT_NAME:-}" ]] ||
  die 'Unset DOCKER_HOST, COMPOSE_FILE and COMPOSE_PROJECT_NAME to select the local managed project.'
root="$HOME/.local/share/simpleai-compute"
[[ ! -L "$root" ]] || die 'Refusing a symlinked worker registry.'
shopt -s nullglob
configs=( "$root"/*/docker-compose.yml )
if (( ${#configs[@]} == 0 )); then echo 'No installed SimpleAI workers.'; exit 0; fi
if [[ -z "$name" && "$all" == 0 ]]; then
  (( ${#configs[@]} == 1 )) || { usage; printf 'Installed: %s\n' "${configs[@]}"; exit 2; }
  name="$(basename "$(dirname "${configs[0]}")")"
fi
selected=()
for config in "${configs[@]}"; do
  worker="$(basename "$(dirname "$config")")"
  [[ "$all" == 1 || "$worker" == "$name" ]] && selected+=("$worker")
done
(( ${#selected[@]} > 0 )) || die 'No matching worker.'
printf 'Selected managed worker(s): %s\n' "${selected[*]}"
echo 'Removal includes model files and enrollment identities. This cannot be undone.'
if (( ! purge )); then echo 'Preview only. Add --purge to proceed.'; exit 0; fi
if (( offline )); then
  echo 'OFFLINE removal: verify this specific worker has already been removed/revoked on the proxy.'
  echo 'No proxy drain can be verified; any remaining local inference may be interrupted.'
fi
if (( ! yes )); then
  [[ -t 0 ]] || die 'Interactive confirmation required (or explicitly use --yes).'
  read -r -p 'Type REMOVE to delete the selected worker data: ' answer
  [[ "$answer" == REMOVE ]] || die 'Cancelled.'
fi
command -v python3 >/dev/null && command -v docker >/dev/null && command -v flock >/dev/null ||
  die 'Python, Docker and flock are required.'
if ! docker info >/dev/null 2>&1; then
  # Only re-enter a pre-existing, authorized local docker group.
  if [[ "${SIMPLEAI_UNINSTALL_GROUP_REENTRY:-}" != 1 &&
        "$(stat -c %G /var/run/docker.sock 2>/dev/null || :)" == docker ]] &&
     command -v sg >/dev/null && id -nG "$(id -un)" | tr ' ' '\n' | grep -qx docker; then
    export SIMPLEAI_UNINSTALL_GROUP_REENTRY=1
    printf -v command '%q ' bash "$0" "$@" --yes
    exec sg docker -c "$command"
  fi
  die 'Local Docker unavailable. No data removed.'
fi
endpoint="$(docker context inspect --format '{{.Endpoints.docker.Host}}')" || die 'Cannot verify Docker context.'
[[ "$endpoint" == unix:///* ]] || die 'Refusing a non-local Docker endpoint.'

# One-time migration for old listeners that kept fd 9 open after a
# completed update. Never unlink the lock or terminate an active update.
recover_legacy_lock() {
  python3 - "$1" "$2" <<'PY'
import fcntl, json, os, pathlib, signal, stat, subprocess, sys, time
directory = pathlib.Path(sys.argv[1])
name = sys.argv[2]
lock = directory / ".update.lock"
service = f"simpleai-compute-listener@{name}.service"

def run(*args):
    return subprocess.check_output(["systemctl", "--user", *args],
                                   text=True, timeout=5).strip()

def proc(pid):
    return pathlib.Path("/proc") / str(pid)

def children(pid):
    return [int(x) for x in (proc(pid) / "task" / str(pid) / "children").read_text().split()]

def args(pid):
    return (proc(pid) / "cmdline").read_bytes().rstrip(b"\0").decode().split("\0")

def start(pid):
    return (proc(pid) / "stat").read_text().rsplit(")", 1)[1].split()[19]

def paused(pid):
    return (proc(pid) / "stat").read_text().rsplit(")", 1)[1].split()[0] in ("T", "t")

def idle_sleep(pid):
    ids = children(pid)
    if len(ids) != 1:
        return False
    command = args(ids[0])
    return len(command) == 2 and pathlib.Path(command[0]).name == "sleep" and command[1] == "20"

def is_legacy_holder(pid):
    if proc(pid).stat().st_uid != os.getuid():
        return False
    command = args(pid)
    if (len(command) != 4 or pathlib.Path(command[0]).name != "bash"
            or pathlib.Path(command[1]) != directory / "auto-update.sh"
            or command[2:] != ["--listen", name]):
        return False
    actual = (proc(pid) / "fd/9").stat()
    expected = lock.stat()
    if (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino):
        return False
    return any(line.startswith("lock:") and "FLOCK" in line and "WRITE" in line
               for line in (proc(pid) / "fdinfo/9").read_text().splitlines())

def completed_report():
    report_path = directory / ".host-updater-status.json"
    if report_path.stat().st_size > 2048:
        return False
    report = json.loads(report_path.read_text())
    return (report.get("implementation_revision", 1) in (1, 2)
            and report.get("last_result") in ("updated", "updated_unverified",
                "up_to_date", "deferred", "blocked", "rolled_back", "failed")
            and isinstance(report.get("reported_at"), int)
            and 0 <= time.time() - report["reported_at"] <= 180)

def recover():
    if (directory.is_symlink() or not directory.is_dir()
            or directory.stat().st_uid != os.getuid()):
        return 2
    # Open without truncation and never follow a symlink.
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return 2
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return 0
        except BlockingIOError:
            pass
    finally:
        os.close(fd)
    script = directory / "auto-update.sh"
    if script.is_symlink() or script.stat().st_size > 262144:
        return 2
    source = script.read_text()
    if ("# SimpleAI Managed Worker Updater v1" not in source
            or "# SimpleAI updater release:" in source or not completed_report()):
        return 2
    main = int(run("show", "-p", "MainPID", "--value", service))
    if main <= 1:
        return 2
    # Some installs re-enter an existing docker group through sg.
    # Search only this service's small process subtree.
    candidates, pending = [], [main]
    for _ in range(16):
        if not pending:
            break
        pid = pending.pop()
        try:
            if is_legacy_holder(pid):
                candidates.append(pid)
            pending.extend(children(pid))
        except (OSError, ValueError, UnicodeError):
            try:
                pending.extend(children(pid))
            except OSError:
                pass
    if pending or len(candidates) != 1:
        return 2
    pid = candidates[0]
    identity = start(pid)
    if not idle_sleep(pid):
        return 2
    # Freeze the verified old shell briefly, then re-check the child and
    # lock. It cannot begin another image update while we inspect it.
    stopped = False
    try:
        os.kill(pid, signal.SIGSTOP)
        stopped = True
        for _ in range(30):
            if paused(pid):
                break
            time.sleep(.02)
        if (start(pid) != identity or not paused(pid)
                or not is_legacy_holder(pid) or not idle_sleep(pid)
                or not completed_report()
                or int(run("show", "-p", "MainPID", "--value", service)) != main):
            return 2
        subprocess.run(["systemctl", "--user", "stop", service],
                       check=True, timeout=30)
        print("Recovered an idle legacy listener holding a completed update lock.")
        return 10
    finally:
        # Never strand a suspended process on a validation/stop failure.
        if stopped:
            try:
                if start(pid) == identity:
                    os.kill(pid, signal.SIGCONT)
            except OSError:
                pass

try:
    sys.exit(recover())
except (OSError, ValueError, TypeError, UnicodeError, subprocess.SubprocessError):
    sys.exit(2)
PY
}


remove_one() (
  local name="$1" dir="$root/$1" project="simpleai-node-${1,,}" rc=0
  [[ "$name" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$ ]] || die 'Invalid project name.'
  [[ -d "$dir" && ! -L "$dir" && -O "$dir" && -f "$dir/docker-compose.yml" && ! -L "$dir/docker-compose.yml" &&
     -f "$dir/.env" && ! -L "$dir/.env" ]] || die 'Not a safe managed project.'
  grep -Fxq '# Generated by SimpleAI Proxy. This is an isolated worker-only project.' "$dir/docker-compose.yml" ||
    die 'Not a generated SimpleAI worker project.'
  cd "$dir"
  # Validate actual resolved project before allowing any mutation. No
  # external or shared volume, bind mount, extra service or network removal.
  docker compose -f docker-compose.yml config --format json | python3 -I -c '
import json, sys
c = json.load(sys.stdin)
p = sys.argv[1]
assert c.get("name") == p and set(c.get("services", {})) == {"compute-worker"}
s = c["services"]["compute-worker"]
assert s.get("image") == "ghcr.io/lukacek/simple-aiproxy-worker:latest"
assert not s.get("privileged")
v = c.get("volumes", {})
assert set(v) == {"worker-data", "worker-models"}
for k, x in v.items():
    assert not x.get("external") and x.get("name") == p + "_" + k
mounts = s.get("volumes", [])
assert len(mounts) == 2
assert {(m.get("type"), m.get("source"), m.get("target")) for m in mounts} == {
    ("volume", "worker-data", "/data"), ("volume", "worker-models", "/models")}
assert set(c.get("networks", {})) <= {"default"}
for x in c.get("networks", {}).values():
    assert not x.get("external") and x.get("name") == p + "_default"
' "$project" || die 'Unexpected Compose configuration; no project was removed.'
  # Project ownership labels are checked separately from YAML.
  python3 -I - "$project" <<'PY'
import json, subprocess, sys
p=sys.argv[1]
def run(*a):
    return subprocess.check_output(["docker", *a], text=True, timeout=15)
for cid in run("ps","-aq","--filter","label=com.docker.compose.project="+p).split():
    labels=json.loads(run("inspect","--format","{{json .Config.Labels}}",cid))
    assert labels.get("com.docker.compose.project")==p
    assert labels.get("com.docker.compose.service")=="compute-worker"
for v in run("volume","ls","-q","--filter","label=com.docker.compose.project="+p).split():
    assert v in (p+"_worker-data",p+"_worker-models")
for key in ("worker-data","worker-models"):
    name=p+"_"+key
    result=subprocess.run(["docker","volume","inspect",name],capture_output=True,text=True,timeout=15)
    if result.returncode:
        # Distinguish an absent volume from daemon or permission failure.
        assert name not in run("volume","ls","-q").split()
        continue
    labels=json.loads(result.stdout)[0].get("Labels") or {}
    assert labels.get("com.docker.compose.project")==p and labels.get("com.docker.compose.volume")==key
    # Don't remove a volume attached to any foreign container.
    for cid in run("ps","-aq","--filter","volume="+name).split():
        labels=json.loads(run("inspect","--format","{{json .Config.Labels}}",cid))
        assert labels.get("com.docker.compose.project")==p and labels.get("com.docker.compose.service")=="compute-worker"
PY
  recover_legacy_lock "$dir" "$name" || rc=$?
  [[ "$rc" == 0 || "$rc" == 10 ]] || die 'Update active or lock not verifiably stale. Retry after it completes.'
  # Recovery may have stopped a verified idle old listener. Restore it
  # even if acquiring the lock now fails.
  local paused=0 destructive_started=0 finished=0 lease=''
  if [[ "$rc" == 10 ]]; then paused=1; fi
  restore() {
    if (( ! destructive_started && ! finished )); then
      if [[ -n "$lease" ]]; then
        timeout 15s docker compose -f docker-compose.yml exec -T compute-worker python -c '
import json, os, pathlib, sys, urllib.request
i=json.loads(pathlib.Path("/data/identity.json").read_text())
body={k:i[k] for k in ("node_id","node_secret")}
body.update(lease=sys.argv[1],action="release")
req=urllib.request.Request(os.environ["SIMPLEAI_PROXY_URL"].rstrip("/")+"/compute/update-drain",data=json.dumps(body).encode(),headers={"Content-Type":"application/json"})
urllib.request.urlopen(req,timeout=10).close()
' "$lease" >/dev/null 2>&1 || :
      fi
      # Release the lock before restarting the manager. Bound recovery
      # commands so a failed removal cannot hang the terminal indefinitely.
      flock -u 9 2>/dev/null || :
      if (( paused )); then
        timeout 20s systemctl --user enable --now "simpleai-compute-update@$name.timer" "simpleai-compute-listener@$name.service" 2>/dev/null ||
          echo 'Could not restore updater automatically; inspect systemd user services.' >&2
      fi
    fi
  }
  trap restore EXIT
  exec 9>"$dir/.update.lock"
  flock -n 9 || die 'Update active; nothing removed.'
  # Check active requests and obtain the existing bounded proxy drain lease.
  # Explicitly refuse a running worker when the proxy cannot confirm it.
  cid="$(docker compose -f docker-compose.yml ps -q compute-worker)"
  if [[ -n "$cid" ]] && (( ! offline )); then
    lease="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
    if ! timeout 30s docker compose -f docker-compose.yml exec -T compute-worker python -c '
import json, os, pathlib, sys, time, urllib.request
from urllib.parse import urlsplit
origin=os.environ["SIMPLEAI_PROXY_URL"].rstrip("/")
parsed=urlsplit(origin)
assert parsed.scheme=="https" and parsed.hostname and not parsed.username and not parsed.password and not parsed.path and not parsed.query and not parsed.fragment
identity=json.loads(pathlib.Path("/data/identity.json").read_text())
body={k:identity[k] for k in ("node_id","node_secret")}
body.update(lease=sys.argv[1],action="acquire")
def request():
    req=urllib.request.Request(origin+"/compute/update-drain",data=json.dumps(body).encode(),headers={"Content-Type":"application/json"})
    with urllib.request.urlopen(req,timeout=10) as r: return json.load(r)
try:
    result=request()
    assert result.get("drained") is True
    s=json.loads(pathlib.Path("/data/worker-runtime-status.json").read_text())
    assert 0<=time.time()-s["updated_at"]<=30
    m=s["models"]
    assert m.get("busy") is False and not m.get("running_tasks") and not m.get("prefetch_pending")
except Exception:
    body["action"]="release"
    try: request()
    except Exception: pass
    raise SystemExit(1)
' "$lease" >/dev/null 2>&1; then
      die 'Worker is busy or drain not confirmed. No container or data removed.'
    fi
  fi
  # Stop only owned unit instances, while holding the same update lock.
  # No listener can start a container replacement now.
  units="$HOME/.config/systemd/user"
  for unit in simpleai-compute-update@.timer simpleai-compute-update@.service simpleai-compute-listener@.service; do
    file="$units/$unit"
    if [[ -e "$file" || -L "$file" ]]; then
      [[ -f "$file" && ! -L "$file" ]] && grep -Fxq '# SimpleAI Managed Worker Updater v1' "$file" ||
        die 'Unmanaged unit detected; refusing removal.'
    fi
  done
  paused=1
  timeout 45s systemctl --user disable --now "simpleai-compute-update@$name.timer" "simpleai-compute-listener@$name.service"
  timeout 45s systemctl --user stop "simpleai-compute-update@$name.service"
  # Avoid down --remove-orphans and global prune. The validated project
  # contains only this service and two owned volumes. If teardown partly
  # fails, keep local metadata and disabled services for a safe retry.
  destructive_started=1
  docker compose -f docker-compose.yml down --volumes ||
    die 'Docker teardown incomplete. Local files retained; rerun removal after resolving Docker errors.'
  remaining_containers="$(docker ps -aq --filter "label=com.docker.compose.project=$project")" ||
    die 'Cannot verify remaining containers; local metadata retained.'
  [[ -z "$remaining_containers" ]] || die 'Worker containers remain; local metadata retained.'
  volumes="$(docker volume ls -q)" || die 'Cannot verify Docker volumes; local metadata retained.'
  for volume in worker-data worker-models; do
    if grep -Fxq "${project}_$volume" <<< "$volumes"; then
      die 'Worker volume remains; local metadata retained.'
    fi
  done
  # Only remove the dedicated installation folder after Docker succeeded.
  python3 -I - "$root" "$name" <<'PY'
import pathlib, re, shutil, sys
root=pathlib.Path(sys.argv[1])
name=sys.argv[2]
assert not root.is_symlink() and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}",name)
target=root/name
assert target.is_dir() and not target.is_symlink() and target.parent==root
shutil.rmtree(target)
PY
  finished=1
  # Rollback tag is unique to this managed worker. Never force-remove images.
  docker image rm "simpleai-compute-rollback:${name,,}" >/dev/null 2>&1 || :
  printf 'Removed %s. Remove/revoke its old offline record in Compute Nodes if desired.\n' "$name"
)
for worker in "${selected[@]}"; do remove_one "$worker"; done
remaining=( "$root"/*/docker-compose.yml )
if (( ${#remaining[@]} == 0 )); then
  units="$HOME/.config/systemd/user"
  for unit in simpleai-compute-update@.timer simpleai-compute-update@.service simpleai-compute-listener@.service; do
    file="$units/$unit"
    if [[ -f "$file" && ! -L "$file" ]] && grep -Fxq '# SimpleAI Managed Worker Updater v1' "$file"; then
      rm -- "$file"
    fi
  done
  systemctl --user daemon-reload || :
  for launcher in "$HOME/.local/bin/simpleai-tui" "$HOME/.local/bin/simpleai-uninstall"; do
    if [[ -f "$launcher" && ! -L "$launcher" ]] &&
       grep -Eq '^# SimpleAI (Compute Worker managed TUI shortcut|managed worker uninstall v1)$' "$launcher"; then
      rm -- "$launcher"
    fi
  done
  rmdir "$root" 2>/dev/null || :
fi
echo 'Done. Shared Docker packages, image cache, group access and other applications were preserved.'
