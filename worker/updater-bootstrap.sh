#!/usr/bin/env bash
# SimpleAI stable updater bootstrap v1
# SimpleAI bootstrap release: 1
# Installed once by the operator. Fetches ONLY the fixed updater endpoint
# from the locally authorized HTTPS origin, never from a worker/WSS message.
set -Eeuo pipefail
set +x
umask 077
BOOTSTRAP_RELEASE=1
if [[ "${1:-}" == "--self-check" && $# -eq 1 ]]; then
  printf '%s\n' "$BOOTSTRAP_RELEASE"
  exit 0
fi
export SIMPLEAI_BOOTSTRAP_RELEASE="$BOOTSTRAP_RELEASE"
mode="${1:-}"
name="${2:-}"
[[ "$name" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$ ]] || exit 2
if [[ "$mode" == "--confirm" || "$mode" == "--confirm-bootstrap" ]]; then
  [[ $# -eq 3 && "$3" =~ ^[1-9][0-9]{0,5}$ ]] || exit 2
else
  [[ $# -eq 2 ]] || exit 2
fi
dir="$HOME/.local/share/simpleai-compute/$name"
core="$dir/auto-update.sh"
[[ -d "$dir" && ! -L "$dir" && -f "$core" && ! -L "$core" ]] || exit 2
[[ -f "$dir/.updater-origin" && ! -L "$dir/.updater-origin" ]] || exit 2
origin="$(cat "$dir/.updater-origin")"
[[ "$origin" =~ ^https://[A-Za-z0-9.-]+(:[0-9]{1,5})?$ ]] || exit 2
[[ -f "$dir/.env" && ! -L "$dir/.env" ]] || exit 2
[[ "$(sed -n 's/^SIMPLEAI_PROXY_URL=//p' "$dir/.env")" == "$origin" ]] || exit 2
export SIMPLEAI_UPDATER_SUPERVISED=1

release() {
  local v
  v="$(sed -n 's/^# SimpleAI updater release: \([0-9][0-9]*\)$/\1/p' "$1" | head -n 1)"
  [[ "$v" =~ ^[1-9][0-9]{0,5}$ ]] || return 1
  printf '%s\n' "$v"
}
status() {
  local tmp
  tmp="$(mktemp "$dir/.updater-status.XXXXXXXX")" || return 1
  printf '%s\n' "$1" > "$tmp" || { rm -f -- "$tmp"; return 1; }
  mv -f -- "$tmp" "$dir/.updater-self-status" || { rm -f -- "$tmp"; return 1; }
}

bootstrap_release() {
  local v
  v="$(sed -n 's/^# SimpleAI bootstrap release: \([0-9][0-9]*\)$/\1/p' "$1" | head -n 1)"
  [[ "$v" =~ ^[1-9][0-9]{0,5}$ ]] || return 1
  printf '%s\n' "$v"
}
bootstrap_current() {
  [[ "${SIMPLEAI_BOOTSTRAP_SUPERVISED:-0}" != 1 ]] ||
    [[ "$(bootstrap_release "$dir/updater-bootstrap.sh")" == "$BOOTSTRAP_RELEASE" ]]
}
refresh_bootstrap_locked() (
  [[ "${SIMPLEAI_BOOTSTRAP_SUPERVISED:-0}" == 1 ]] || exit 0
  local target="$dir/updater-bootstrap.sh" temp current candidate digest backup marker
  [[ -f "$target" && ! -L "$target" ]] || exit 1
  [[ ! -f "$dir/.bootstrap-pending" ]] || exit 0
  current="$(bootstrap_release "$target")" || exit 1
  temp="$(mktemp "$dir/.bootstrap-download.XXXXXXXX")" || exit 1
  trap 'rm -f -- "$temp"' EXIT
  if ! curl -q -fsS --proto '=https' --connect-timeout 10 --max-time 45 --max-filesize 262144 \
      "$origin/compute/updater-bootstrap.sh" -o "$temp"; then exit 0; fi
  if ! candidate="$(bootstrap_release "$temp")" ||
     ! head -n 5 "$temp" | grep -Fxq '# SimpleAI stable updater bootstrap v1' ||
     ! bash -n "$temp" || [[ "$(wc -c < "$temp")" -gt 262144 ]]; then exit 0; fi
  (( candidate > current )) || exit 0
  digest="$(sha256sum "$temp" | cut -d' ' -f1)" || exit 1
  [[ "$digest" != "$(cat "$dir/.bootstrap-rejected-digest" 2>/dev/null || :)" ]] || exit 0
  [[ "$(timeout 10s bash "$temp" --self-check)" == "$candidate" ]] || exit 0
  backup="$(mktemp "$dir/.bootstrap-backup.XXXXXXXX")" || exit 1
  cp -- "$target" "$backup" && chmod 700 "$backup" "$temp" ||
    { rm -f -- "$backup"; exit 1; }
  mv -f -- "$backup" "$dir/.bootstrap-previous.sh" || { rm -f -- "$backup"; exit 1; }
  marker="$(mktemp "$dir/.bootstrap-pending.XXXXXXXX")" || exit 1
  printf '%s\n' "$digest" > "$marker" || { rm -f -- "$marker"; exit 1; }
  mv -f -- "$marker" "$dir/.bootstrap-pending" || { rm -f -- "$marker"; exit 1; }
  mv -f -- "$temp" "$target" || { rm -f -- "$dir/.bootstrap-pending"; exit 1; }
  printf '%s\n' installed > "$dir/.bootstrap-self-status" || :
  printf 'SimpleAI bootstrap: activated supervisor release %s\n' "$candidate"
)
confirm_bootstrap() (
  exec 9>"$dir/.update.lock" || exit 1
  flock -n 9 || exit 1
  [[ "$(bootstrap_release "$dir/updater-bootstrap.sh")" == "$1" ]] || exit 1
  local digest
  digest="$(sha256sum "$dir/updater-bootstrap.sh" | cut -d' ' -f1)" || exit 1
  [[ "$digest" == "$(cat "$dir/.bootstrap-pending" 2>/dev/null || :)" ]] || exit 1
  rm -f -- "$dir/.bootstrap-pending" || exit 1
  printf '%s\n' current > "$dir/.bootstrap-self-status" || :
)

refresh_uninstaller_locked() (
  [[ "${SIMPLEAI_BOOTSTRAP_SUPERVISED:-0}" == 1 ]] || exit 0
  local target="$HOME/.local/bin/simpleai-uninstall" temp current candidate
  [[ -f "$target" && ! -L "$target" ]] &&
    grep -Fxq '# SimpleAI managed worker uninstall v1' "$target" || exit 0
  current="$(sed -n 's/^# SimpleAI uninstaller release: \([0-9][0-9]*\)$/\1/p' "$target" | head -n 1)"
  [[ "$current" =~ ^[1-9][0-9]{0,5}$ ]] || exit 0
  temp="$(mktemp "$HOME/.local/bin/.simpleai-uninstall.XXXXXXXX")" || exit 1
  trap 'rm -f -- "$temp"' EXIT
  if ! curl -q -fsS --proto '=https' --connect-timeout 10 --max-time 45 --max-filesize 262144 \
      "$origin/compute/uninstall.sh" -o "$temp"; then exit 0; fi
  candidate="$(sed -n 's/^# SimpleAI uninstaller release: \([0-9][0-9]*\)$/\1/p' "$temp" | head -n 1)"
  [[ "$candidate" =~ ^[1-9][0-9]{0,5}$ ]] &&
    (( candidate > current )) &&
    head -n 5 "$temp" | grep -Fxq '# SimpleAI managed worker uninstall v1' &&
    bash -n "$temp" && [[ "$(wc -c < "$temp")" -le 262144 ]] || exit 0
  chmod 700 "$temp" && mv -f -- "$temp" "$target" || exit 1
)
# The lock belongs to a short-lived subshell, not the long-lived listener.
refresh() (
  exec 9>"$dir/.update.lock" || exit 1
  flock -n 9 || exit 0
  local now last current candidate digest temp
  # A crash between writing a pending marker and renaming the candidate
  # must not permanently block future upgrades.
  if [[ -f "$dir/.bootstrap-pending" ]]; then
    digest="$(sha256sum "$dir/updater-bootstrap.sh" | cut -d' ' -f1)" || exit 1
    [[ "$digest" != "$(cat "$dir/.bootstrap-pending")" ]] || exit 0
    rm -f -- "$dir/.bootstrap-pending" || exit 1
  fi
  digest="$(sha256sum "$core" | cut -d' ' -f1)" || exit 1
  if [[ -f "$dir/.updater-pending" ]]; then
    [[ "$digest" != "$(cat "$dir/.updater-pending")" ]] || exit 0
    rm -f -- "$dir/.updater-pending" || exit 1
  fi
  now="$(date +%s)"
  last="$(cat "$dir/.updater-last-refresh" 2>/dev/null || :)"
  if [[ "$last" =~ ^[0-9]{1,12}$ ]] && (( now >= last && now - last < 900 )); then
    exit 0
  fi
  temp="$(mktemp "$dir/.updater-refresh.XXXXXXXX")" || exit 1
  trap 'rm -f -- "$temp"' EXIT
  printf '%s\n' "$now" > "$temp" || exit 1
  mv -f -- "$temp" "$dir/.updater-last-refresh" || exit 1
  refresh_bootstrap_locked || :
  [[ ! -f "$dir/.bootstrap-pending" ]] || exit 0
  refresh_uninstaller_locked || :
  temp="$(mktemp "$dir/.updater-download.XXXXXXXX")" || exit 1
  if ! curl -q -fsS --proto '=https' --connect-timeout 10 --max-time 45 --max-filesize 262144 \
      "$origin/compute/auto-update.sh" -o "$temp"; then
    status download_failed
    exit 0
  fi
  current="$(release "$core")" || exit 2
  if ! candidate="$(release "$temp")" || ! head -n 5 "$temp" | grep -Fxq '# SimpleAI Managed Worker Updater v1' ||
     ! bash -n "$temp" || [[ "$(wc -c < "$temp")" -gt 262144 ]]; then
    status rejected
    exit 0
  fi
  # Version increases are mandatory; no remote downgrade or same-version swap.
  if (( candidate <= current )); then
    status current
    exit 0
  fi
  digest="$(sha256sum "$temp" | cut -d' ' -f1)"
  if [[ "$digest" == "$(cat "$dir/.updater-rejected-digest" 2>/dev/null || :)" ]]; then
    status rejected
    exit 0
  fi
  # Trusted same-origin code; test its local contract and Docker access
  # before activation. Never use an arbitrary URL or command from telemetry.
  if [[ "$(timeout 10s bash "$temp" --self-check)" != "$candidate" ]] ||
     ! timeout 30s bash "$temp" --probe "$name" >/dev/null 2>&1; then
    status rejected
    exit 0
  fi
  local backup
  backup="$(mktemp "$dir/.updater-backup.XXXXXXXX")" || exit 1
  cp -- "$core" "$backup" || { rm -f -- "$backup"; exit 1; }
  chmod 700 "$backup" "$temp" || { rm -f -- "$backup"; exit 1; }
  mv -f -- "$backup" "$dir/.updater-previous.sh" || { rm -f -- "$backup"; exit 1; }
  local marker
  marker="$(mktemp "$dir/.updater-pending.XXXXXXXX")" || exit 1
  printf '%s\n' "$digest" > "$marker" || { rm -f -- "$marker"; exit 1; }
  mv -f -- "$marker" "$dir/.updater-pending" || { rm -f -- "$marker"; exit 1; }
  mv -f -- "$temp" "$core" || { rm -f -- "$dir/.updater-pending"; exit 1; }
  status installed || :
  printf 'SimpleAI bootstrap: activated updater release %s\n' "$candidate"
)
rollback_early_failure() (
  exec 9>"$dir/.update.lock" || exit 1
  flock -n 9 || exit 1
  local digest="$1" backup="$dir/.updater-previous.sh" tmp marker
  [[ "$digest" =~ ^[a-f0-9]{64}$ ]] || exit 1
  [[ "$digest" == "$(cat "$dir/.updater-pending" 2>/dev/null || :)" ]] || exit 1
  [[ "$digest" == "$(sha256sum "$core" | cut -d' ' -f1)" ]] || exit 1
  [[ -f "$backup" && ! -L "$backup" ]] || exit 1
  bash -n "$backup" || exit 1
  tmp="$(mktemp "$dir/.updater-restore.XXXXXXXX")" || exit 1
  cp -- "$backup" "$tmp" || { rm -f -- "$tmp"; exit 1; }
  chmod 700 "$tmp" || { rm -f -- "$tmp"; exit 1; }
  marker="$(mktemp "$dir/.updater-rejected.XXXXXXXX")" || { rm -f -- "$tmp"; exit 1; }
  printf '%s\n' "$digest" > "$marker" || { rm -f -- "$marker" "$tmp"; exit 1; }
  mv -f -- "$marker" "$dir/.updater-rejected-digest" || { rm -f -- "$marker" "$tmp"; exit 1; }
  mv -f -- "$tmp" "$core" || { rm -f -- "$tmp"; exit 1; }
  rm -f -- "$dir/.updater-pending" || :
  status rolled_back || :
  printf 'SimpleAI bootstrap: restored last updater after early listener failure\n'
)
confirm_running_release() (
  exec 9>"$dir/.update.lock" || exit 1
  flock -n 9 || exit 1
  local pending
  [[ "$(release "$core")" == "$1" ]] || exit 1
  pending="$(cat "$dir/.updater-pending" 2>/dev/null || :)"
  if [[ "$pending" =~ ^[a-f0-9]{64}$ && "$pending" == "$(sha256sum "$core" | cut -d' ' -f1)" ]]; then
    rm -f -- "$dir/.updater-pending" || exit 1
    status current || :
  fi
)
case "$mode" in
  --refresh) refresh ;;
  --confirm) confirm_running_release "$3" ;;
  --confirm-bootstrap) confirm_bootstrap "$3" ;;
  --probe) exec bash "$core" --probe "$name" ;;
  --check)
    refresh || :
    if ! bootstrap_current || [[ -f "$dir/.bootstrap-pending" || -f "$dir/.updater-pending" ]]; then
      printf '%s\n' 'SimpleAI bootstrap: waiting for listener to confirm the new host updater.'
      exit 0
    fi
    exec bash "$core" --check "$name"
    ;;
  --listen)
    while :; do
      refresh || :
      bootstrap_current || exit 76
      digest="$(sha256sum "$core" | cut -d' ' -f1)"
      rc=0
      bash "$core" --listen "$name" || rc=$?
      # A clean handoff at an idle boundary is not a failure.
      if (( rc == 75 )) && [[ "$digest" != "$(sha256sum "$core" | cut -d' ' -f1)" ]]; then continue; fi
      if (( rc == 76 )); then exit 76; fi
      # Only a still-unconfirmed exact candidate can be rolled back.
      # Never terminate a running worker, nor restore over an active update.
      if rollback_early_failure "$digest"; then
        continue
      fi
      exit "$rc"
    done
    ;;
  *) exit 2 ;;
esac
