#!/usr/bin/env bash
# SimpleAI stable host launcher v1
# Minimal local recovery anchor. Only supervises files in the managed folder.
set -Eeuo pipefail
umask 077
mode="${1:-}" name="${2:-}"
[[ $# -eq 2 && "$name" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$ ]] || exit 2
dir="$HOME/.local/share/simpleai-compute/$name"
boot="$dir/updater-bootstrap.sh"
[[ -d "$dir" && ! -L "$dir" && -f "$boot" && ! -L "$boot" ]] || exit 2
export SIMPLEAI_BOOTSTRAP_SUPERVISED=1
rollback() (
  exec 9>"$dir/.update.lock" || exit 1
  flock -n 9 || exit 1
  local digest="$1" previous="$dir/.bootstrap-previous.sh" temp
  [[ "$digest" =~ ^[a-f0-9]{64}$ ]] || exit 1
  [[ "$digest" == "$(cat "$dir/.bootstrap-pending" 2>/dev/null || :)" ]] || exit 1
  [[ "$digest" == "$(sha256sum "$boot" | cut -d' ' -f1)" ]] || exit 1
  [[ -f "$previous" && ! -L "$previous" ]] && bash -n "$previous" || exit 1
  temp="$(mktemp "$dir/.bootstrap-restore.XXXXXXXX")" || exit 1
  trap 'rm -f -- "$temp"' EXIT
  cp -- "$previous" "$temp" && chmod 700 "$temp" || exit 1
  printf '%s\n' "$digest" > "$dir/.bootstrap-rejected-digest" || exit 1
  mv -f -- "$temp" "$boot" || exit 1
  rm -f -- "$dir/.bootstrap-pending" || exit 1
  printf '%s\n' 'rolled_back' > "$dir/.bootstrap-self-status" || :
  echo 'SimpleAI launcher: restored last working bootstrap.'
)
case "$mode" in
  --probe) exec bash "$boot" --probe "$name" ;;
  --check)
    [[ ! -f "$dir/.bootstrap-pending" ]] || exit 0
    exec bash "$boot" --check "$name"
    ;;
  --listen)
    while :; do
      digest="$(sha256sum "$boot" | cut -d' ' -f1)"
      rc=0
      bash "$boot" --listen "$name" || rc=$?
      if (( rc == 76 )); then
        # A handoff is allowed only if the file really changed.
        [[ "$digest" != "$(sha256sum "$boot" | cut -d' ' -f1)" ]] || exit 1
        continue
      fi
      if rollback "$digest"; then continue; fi
      exit "$rc"
    done
    ;;
  *) exit 2 ;;
esac
