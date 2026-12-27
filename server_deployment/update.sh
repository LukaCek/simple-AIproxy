#!/usr/bin/env bash
# Exact-revision rollout with private pre-deploy snapshots and fenced rollback.
set -Eeuo pipefail
umask 077
cd "$(dirname "$0")"
log() { printf '[%s] %s\n' "$(date -u +'%Y-%m-%dT%H:%M:%SZ')" "$*"; }
die() { log "ERROR: $*"; exit 1; }
sha="${EXPECTED_COMMIT_SHA:-}"
[[ "$sha" =~ ^[a-f0-9]{40}$ ]] || die "EXPECTED_COMMIT_SHA must be a complete Git commit"
for tool in docker python3 flock timeout curl; do command -v "$tool" >/dev/null || die "Missing $tool"; done
exec 9>.simpleai-release.lock
flock -n 9 || die "Another release holds the host lock"
candidate="ghcr.io/lukacek/simple-aiproxy:$sha"
selected="$candidate"
compose() { SIMPLEAI_PROXY_IMAGE="$selected" docker compose -f docker-compose.yml "$@"; }
compose config --quiet
previous_container="$(compose ps -q llm-proxy)"
[[ -n "$previous_container" ]] || die "No running previous service; use the documented manual first-install procedure"
previous_image="$(docker inspect --format '{{.Image}}' "$previous_container")"
[[ "$previous_image" =~ ^sha256:[a-f0-9]{64}$ ]] || die "Unknown previous image"
# Pull before the admission fence, while clients can continue using the old release.
timeout 300 docker pull "$candidate" >/dev/null
expected_image="$(docker image inspect "$candidate" --format '{{.Id}}')"
[[ "$expected_image" =~ ^sha256:[a-f0-9]{64}$ ]] || die "Candidate image cannot be identified"
rollback_image="simpleai-proxy-rollback:$(date -u +%Y%m%dT%H%M%SZ)-$$"
docker image tag "$previous_image" "$rollback_image"
mkdir -p cache
gate=cache/.release-drain.json
gate_owned=0
phase=preflight
snapshot=""
record_result() {
    [[ -n "$snapshot" ]] || return 0
    printf '%s\n' "$1" > "$snapshot/result.txt"
}
wait_ready() {
    for i in $(seq 1 30); do
        if compose exec -T llm-proxy python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/', timeout=2).read()" >/dev/null 2>&1; then
            return 0
        fi
        sleep 2
    done
    return 1
}
verify_local() { compose exec -T llm-proxy python - < check_release.py; }
verify_public() {
    curl --fail --silent --show-error --max-time 12 \
      --resolve aiproxy.cekluka.com:443:127.0.0.1 \
      "https://aiproxy.cekluka.com/.well-known/oauth-authorization-server" \
      | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d.get("issuer")=="https://aiproxy.cekluka.com" and d.get("simpleai_consent_revision")=="idempotent-v2"' || return 1
    local auth_status
    auth_status="$(curl --silent --show-error --max-time 12 --resolve aiproxy.cekluka.com:443:127.0.0.1 --output /dev/null --write-out '%{http_code}' "https://aiproxy.cekluka.com/oauth/authorize")" || return 1
    [[ "$auth_status" == 401 ]]
}
check_image() {
    local running
    running="$(compose ps -q llm-proxy)" && [[ -n "$running" ]] &&
    [[ "$(docker inspect --format '{{.Image}}' "$running")" == "$1" ]]
}
finish() {
    local rc=$?
    trap - EXIT INT TERM HUP
    set +e
    if [[ "$rc" != 0 && "$phase" == replacing ]]; then
        log "Candidate failed; stopping candidate before compatibility verification."
        if compose stop --timeout 60 llm-proxy &&
           timeout 90 python3 backup_release.py compatible "$PWD" "$snapshot"; then
            selected="$rollback_image"
            if compose up -d --no-deps --force-recreate --pull never llm-proxy &&
               check_image "$previous_image" && wait_ready && verify_local && verify_public; then
                log "ROLLBACK VERIFIED: previous immutable image restored; live database untouched."
                record_result rollback_verified
            else
                log "URGENT: rollback health verification failed. Manual intervention required."
                record_result rollback_failed
            fi
        else
            log "URGENT: could not stop candidate or schema/integrity differs. No automatic restore or downgrade."
            record_result rollback_blocked
        fi
    elif [[ "$rc" != 0 ]]; then
        log "Release aborted before service replacement; old service untouched."
        record_result aborted
    fi
    if [[ "$gate_owned" == 1 ]]; then rm -f -- "$gate"; fi
    exit "$rc"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
# Atomic expiring fence shared through the already-mounted cache directory.
# A killed deploy cannot leave clients blocked indefinitely.
python3 - "$gate" <<'PY'
import json, os, sys, time, tempfile
from pathlib import Path
p=Path(sys.argv[1])
fd,tmp=tempfile.mkstemp(dir=p.parent,prefix=".release-drain-")
with os.fdopen(fd,"w") as f:
    json.dump({"expires":time.time()+900},f)
os.replace(tmp,p)
PY
gate_owned=1
# The previous release might predate the fence. Require two idle samples.
# Do not force-interrupt known active requests when the wait budget expires.
deadline=$((SECONDS+120))
idle=0
while (( SECONDS < deadline )); do
    counts="$(compose exec -T llm-proxy python - drain < check_release.py)"
    [[ "$counts" =~ ^(fenced|legacy)\ ([0-9]+)$ ]] || die "Invalid drain response"
    mode="${BASH_REMATCH[1]}"
    n="${BASH_REMATCH[2]}"
    if [[ "$n" == 0 ]]; then idle=$((idle+1)); else idle=0; fi
    if (( idle >= 2 )); then break; fi
    log "Waiting for existing requests ($mode, activity count $n)"
    sleep 3
done
(( idle >= 2 )) || die "Active requests did not drain within 120s; retry deployment later"
log "Idle checks passed ($mode); taking pre-deploy SQLite/config snapshot."
snapshot="$(timeout --kill-after=5 180 python3 backup_release.py backup "$PWD" "$previous_image" "$sha")"
[[ -f "$snapshot/metadata.json" && -f "$snapshot/app.db" ]] || die "Incomplete snapshot"
# Recheck after backup: race in the initial legacy rollout remains possible.
counts="$(compose exec -T llm-proxy python - drain < check_release.py)"
[[ "$counts" == "$mode 0" ]] || die "New activity during backup; leaving service running"
phase=replacing
# SIGTERM gives the legacy ASGI server a final bounded graceful shutdown.
compose stop --timeout 60 llm-proxy
compose up -d --no-deps --force-recreate --pull never llm-proxy
check_image "$expected_image"
wait_ready
verify_local
verify_public
# New release must support the fence; validates the shared bind mount too.
counts="$(compose exec -T llm-proxy python - drain < check_release.py)"
[[ "$counts" =~ ^fenced\ [0-9]+$ ]]
record_result verified
phase=complete
log "DEPLOY VERIFIED: $sha; private snapshot and previous immutable image retained."
