#!/usr/bin/env bash
# Real Docker/SQLite, isolated fixture. Only registry pull and external NPM are
# stubbed: no production credentials, no network inference, no real VPS.
set -Eeuo pipefail
real_docker="$(command -v docker)"
root="$(mktemp -d)"
sha="$(printf '%040d' 1)"
candidate="ghcr.io/lukacek/simple-aiproxy:$sha"
export REAL_DOCKER="$real_docker" FIXTURE_CANDIDATE="$candidate"
export COMPOSE_PROJECT_NAME="release-fixture-$$"
cleanup() {
  "$real_docker" compose -f "$root/docker-compose.yml" down --remove-orphans >/dev/null 2>&1 || true
  rm -rf -- "$root"
}
trap cleanup EXIT
cp server_deployment/{update.sh,backup_release.py,check_release.py} "$root/"
mkdir "$root/bin" "$root/cache"
printf 'ADMIN_USERNAME=test\nADMIN_PASSWORD=test\n' > "$root/.env"
printf 'providers: []\n' > "$root/config.yml"
cat > "$root/docker-compose.yml" <<'YAML'
services:
  llm-proxy:
    image: ${SIMPLEAI_PROXY_IMAGE:-release-fixture:old}
    env_file: .env
    volumes:
      - ./app.db:/app/app.db
      - ./cache:/app/cache
YAML
python3 - "$root/app.db" <<'PY'
import sqlite3,sys
with sqlite3.connect(sys.argv[1]) as db:
    db.execute("CREATE TABLE API_Keys(id INTEGER PRIMARY KEY,key TEXT)")
    db.execute("CREATE TABLE ActiveRequests(recovered_at TEXT,lease_expires_at REAL)")
    db.execute("CREATE TABLE important(value TEXT)")
    db.execute("INSERT INTO important VALUES ('initial')")
PY
cat > "$root/Dockerfile" <<'DOCKER'
FROM python:3.11-slim
WORKDIR /app
COPY fixture.py /app/fixture.py
ARG MODE
ENV MODE=$MODE
CMD ["python", "/app/fixture.py"]
DOCKER
cat > "$root/fixture.py" <<'PY'
import json, os, sqlite3, time
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
mode=os.environ["MODE"]
if mode!="old":
    with sqlite3.connect("/app/app.db") as db:
        db.execute("INSERT INTO important VALUES (?)",(mode,))
        if mode=="migrating":
            db.execute("ALTER TABLE important ADD COLUMN extra TEXT")
class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def do_GET(self):
        p=self.path.split("?")[0]
        code=200
        data={"status":"ok"}
        if p=="/admin/config":
            data="Free provider API keys" if mode not in ("bad","migrating") else "broken"
        elif p=="/admin/api/compute/nodes": data={"nodes":[]}
        elif p=="/admin/api/compute/model-policy": data={"models":[]}
        elif p=="/admin/api/compute/queue": data={"waiting":0,"reserved":0,"prefetch_reserved":0}
        elif p=="/admin/logs/live": data={"running":[],"recovered":[]}
        elif p=="/admin/api/release/drain":
            if mode=="old": code=404
            else:
                try: draining=json.loads(Path("/app/cache/.release-drain.json").read_text())["expires"]>time.time()
                except OSError: draining=False
                data={"draining":draining,"active_mutations":0}
        elif p=="/v1/models": code=401
        raw=(data if isinstance(data,str) else json.dumps(data)).encode()
        self.send_response(code);self.send_header("Content-Length",str(len(raw)));self.end_headers();self.wfile.write(raw)
ThreadingHTTPServer(("0.0.0.0",8000),Handler).serve_forever()
PY
for mode in old bad good migrating; do
  "$real_docker" build --quiet --build-arg "MODE=$mode" -t "release-fixture:$mode" "$root" >/dev/null
done
# Restrict mock to this one locally built image, all other Docker operations real.
cat > "$root/bin/docker" <<'MOCK'
#!/bin/bash
if [[ "$1" == pull && "$2" == "$FIXTURE_CANDIDATE" ]]; then
    exec "$REAL_DOCKER" image inspect "$2"
fi
exec "$REAL_DOCKER" "$@"
MOCK
cat > "$root/bin/curl" <<'MOCK'
#!/bin/bash
case "${*: -1}" in
  */.well-known/oauth-authorization-server) printf '%s' '{"issuer":"https://aiproxy.cekluka.com","simpleai_consent_revision":"idempotent-v2"}';;
  */oauth/authorize) printf 401;;
  *) exit 1;;
esac
MOCK
chmod +x "$root/bin/"*
cd "$root"
"$real_docker" compose up -d
for i in $(seq 1 30); do
  if "$real_docker" compose exec -T llm-proxy python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/',timeout=2)" 2>/dev/null; then break; fi
  sleep 1
done
old_id="$("$real_docker" image inspect release-fixture:old --format '{{.Id}}')"
run_update() { PATH="$root/bin:$PATH" EXPECTED_COMMIT_SHA="$sha" bash update.sh; }
current() { "$real_docker" inspect --format '{{.Image}}' "$("$real_docker" compose ps -q llm-proxy)"; }
"$real_docker" tag release-fixture:bad "$candidate"
if run_update; then echo "Bad candidate incorrectly passed"; exit 1; fi
[[ "$(current)" == "$old_id" ]]
grep -q rollback_verified .release-backups/*/result.txt
[[ ! -e cache/.release-drain.json ]]
python3 - <<'PY'
import sqlite3
with sqlite3.connect("app.db") as db:
    assert db.execute("SELECT value FROM important ORDER BY rowid").fetchall()==[("initial",),("bad",)]
PY
"$real_docker" tag release-fixture:good "$candidate"
run_update
[[ "$(current)" == "$("$real_docker" image inspect release-fixture:good --format '{{.Id}}')" ]]
grep -q '^verified$' .release-backups/*/result.txt
"$real_docker" tag release-fixture:migrating "$candidate"
if run_update; then echo "Incompatible candidate incorrectly passed"; exit 1; fi
grep -q rollback_blocked .release-backups/*/result.txt
[[ -z "$("$real_docker" compose ps -q llm-proxy)" ]]
[[ ! -e cache/.release-drain.json ]]
python3 - <<'PY'
import sqlite3
with sqlite3.connect("app.db") as db:
    assert db.execute("SELECT value FROM important ORDER BY rowid").fetchall()==[("initial",),("bad",),("good",),("migrating",)]
PY
echo "PASS: real Docker release, same-schema rollback and incompatible-schema refusal"
