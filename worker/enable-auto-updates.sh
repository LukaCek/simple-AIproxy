#!/usr/bin/env bash
# SimpleAI Compute legacy adoption helper: opt into scheduled image updates
# on every installed production worker owned by this Linux user.
set -Eeuo pipefail
set +x
umask 077

origin="${1:-}"
if [[ ! "$origin" =~ ^https://[A-Za-z0-9.-]+(:[0-9]{1,5})?$ ]]; then
  echo "Usage: bash enable-auto-updates.sh https://YOUR_PROXY_DOMAIN" >&2
  exit 2
fi
command -v docker >/dev/null && command -v curl >/dev/null ||
  { echo "Docker and curl are required." >&2; exit 1; }
if ! docker info >/dev/null 2>&1; then
  # The account may already be authorized but this terminal has stale groups.
  # Repair never adds the account to a root-equivalent group.
  if [[ "${SIMPLEAI_REPAIR_GROUP_REENTRY:-}" != 1 && -z "${DOCKER_HOST:-}" &&
        "$(stat -c %G /var/run/docker.sock 2>/dev/null || :)" == docker ]] &&
     command -v sg >/dev/null &&
     id -nG "$(id -un)" | tr ' ' '\n' | grep -qx docker; then
    export SIMPLEAI_REPAIR_GROUP_REENTRY=1
    exec sg docker -c "curl -fsSL '$origin/compute/enable-auto-updates.sh' | bash -o pipefail -s -- '$origin'"
  fi
  echo "Docker is not accessible for this user. Re-login after group permission changes." >&2
  exit 1
fi

root="$HOME/.local/share/simpleai-compute"
shopt -s nullglob
configs=( "$root"/*/docker-compose.yml )
if (( ${#configs[@]} == 0 )); then
  echo "No installed SimpleAI workers under $root" >&2
  exit 1
fi

tmp="$(mktemp)"
trap 'rm -f -- "$tmp"' EXIT
curl -q -fsS --proto '=https' --connect-timeout 10 --max-time 45 --max-filesize 262144 \
  "$origin/compute/auto-update.sh" -o "$tmp" ||
  { echo "Cannot download update helper. Check production deployment." >&2; exit 1; }
grep -Fq '# SimpleAI Managed Worker Updater v1' "$tmp" ||
  { echo "Unexpected updater response." >&2; exit 1; }
bash -n "$tmp" || exit 1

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

success=0
failed=0
for config in "${configs[@]}"; do
  dir="$(dirname "$config")"
  name="$(basename "$dir")"
  [[ "$name" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$ ]] || continue
  if [[ ! -f "$dir/.env" ]]; then
    echo "Skipping $name: missing .env."
    continue
  fi
  worker_origin="$(sed -n 's/^SIMPLEAI_PROXY_URL=//p' "$dir/.env")"
  if [[ "$worker_origin" != "$origin" ]]; then
    echo "Skipping $name: worker uses a different proxy."
    continue
  fi
  if ! (cd "$dir" && docker compose config --format json | python3 -c '
import json, sys
cfg=json.load(sys.stdin)
assert cfg["services"]["compute-worker"]["image"]=="ghcr.io/lukacek/simple-aiproxy-worker:latest"
' >/dev/null 2>&1); then
    echo "Skipping $name: local test or nonstandard image (not auto-updated)."
    continue
  fi
  echo "Enabling automatic updates for $name..."
  recovered=0
  recovery_status=0
  recover_legacy_lock "$dir" "$name" || recovery_status=$?
  case "$recovery_status" in
    0) ;;
    10) recovered=1 ;;
    *) echo "Updater lock is active or cannot be proven stale for $name. No process was stopped; retry later." >&2
       failed=$((failed+1))
       continue ;;
  esac
  if bash "$tmp" --install "$name" "$origin"; then
    success=$((success+1))
    echo "Checking for an available release immediately (busy workers defer safely)..."
    if ! bash "$dir/updater-bootstrap.sh" --check "$name"; then
      echo "Immediate check failed for $name; timer will retry automatically." >&2
    fi
  else
    failed=$((failed+1))
    if (( recovered )); then
      systemctl --user start "simpleai-compute-listener@$name.service" || :
    fi
    echo "Updater FAILED for $name; existing worker remains running." >&2
  fi
done

# Install the same managed, safe TUI launcher as the current one-line worker
# installer, including multi-worker selection. Never overwrite unmanaged files.
bin="$HOME/.local/bin"
launcher="$bin/simpleai-tui"
mkdir -p "$bin"
if [[ ! -e "$launcher" && ! -L "$launcher" ]] ||
   { [[ -f "$launcher" ]] && grep -Fq '# SimpleAI Compute Worker managed TUI shortcut' "$launcher"; }; then
  out="$(mktemp "$bin/.simpleai-tui.XXXXXXXX")"
  cat > "$out" <<'SIMPLEAI_TUI_LAUNCHER'
#!/usr/bin/env bash
# SimpleAI Compute Worker managed TUI shortcut
set -euo pipefail

root="$HOME/.local/share/simpleai-compute"
usage() {
  printf 'Usage: simpleai-tui [worker-name] [--once]\n' >&2
}
name=''
once=0
for arg in "$@"; do
  case "$arg" in
    --once) once=1 ;;
    --help|-h) usage; exit 0 ;;
    -*)
      usage
      exit 2
      ;;
    *)
      if [[ -n "$name" ]]; then usage; exit 2; fi
      name="$arg"
      ;;
  esac
done

if [[ -n "$name" ]]; then
  if [[ ! "$name" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$ ]]; then
    printf 'Invalid worker name.\n' >&2
    exit 2
  fi
  dir="$root/$name"
  if [[ ! -f "$dir/docker-compose.yml" ]]; then
    printf 'Worker "%s" not installed at %s\n' "$name" "$dir" >&2
    exit 1
  fi
else
  shopt -s nullglob
  configs=( "$root"/*/docker-compose.yml )
  if (( ${#configs[@]} == 0 )); then
    printf 'No installed SimpleAI Compute Workers found.\n' >&2
    exit 1
  fi
  if (( ${#configs[@]} > 1 )); then
    printf 'More than one worker is installed. Choose one:\n' >&2
    for config in "${configs[@]}"; do
      printf '  simpleai-tui %s\n' "$(basename "$(dirname "$config")")" >&2
    done
    exit 2
  fi
  dir="$(dirname "${configs[0]}")"
fi

cd "$dir"
if (( once )); then
  exec docker compose exec -T compute-worker python tui.py --once
fi
if [[ ! -t 0 || ! -t 1 ]]; then
  printf 'Interactive dashboard requires a terminal; use --once for a snapshot.\n' >&2
  exit 2
fi
exec docker compose exec compute-worker python tui.py
SIMPLEAI_TUI_LAUNCHER
  chmod 700 "$out"
  mv -f -- "$out" "$launcher"
  if [[ ":$PATH:" != *":$bin:"* ]]; then
    case "${SHELL:-}" in */zsh) rc="$HOME/.zshrc";; *) rc="$HOME/.bashrc";; esac
    if [[ ! -f "$rc" ]] || ! grep -Fq '# SimpleAI Compute Worker TUI PATH' "$rc"; then
      printf '\n# SimpleAI Compute Worker TUI PATH\nexport PATH="$HOME/.local/bin:$PATH"\n' >> "$rc"
    fi
  fi
  echo "TUI shortcut: ~/.local/bin/simpleai-tui (open a new terminal)."
else
  echo "Existing unmanaged $launcher left unchanged."
fi

echo "Scheduled updates enabled for $success worker(s); failed: $failed."
if (( failed )); then exit 1; fi
if (( ! success )); then
  echo "No eligible production workers found." >&2
  exit 1
fi
