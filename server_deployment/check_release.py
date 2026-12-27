"""Authenticated local release checks, emitting counts/status only (no inference)."""
from __future__ import annotations

import base64
import json
import os
import sqlite3
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = "http://127.0.0.1:8000"


def auth():
    user = os.environ.get("ADMIN_USERNAME", "admin")
    password = os.environ.get("ADMIN_PASSWORD", "admin")
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def get(route, authorization=None, max_bytes=8 * 1024 * 1024):
    request = Request(ROOT + route, headers={"Accept": "application/json",
                      **({"Authorization": authorization} if authorization else {})})
    with urlopen(request, timeout=5) as response:
        body = response.read(max_bytes + 1)
    if len(body) > max_bytes:
        raise RuntimeError("Oversized health-check response")
    return body


def json_get(route):
    return json.loads(get(route, auth()))


def drain_counts():
    try:
        gate = json_get("/admin/api/release/drain")
        if gate.get("draining") is not True:
            raise RuntimeError("Deployment admission fence not active")
        active = gate["active_mutations"]
        mode = "fenced"
    except HTTPError as exc:
        if exc.code != 404:
            raise
        # First rollout: old release only tracks chat requests, not audio.
        active = 0
        mode = "legacy"
    with sqlite3.connect("file:/app/app.db?mode=ro", uri=True, timeout=5) as db:
        # Production binds app.db alone, not its WAL sidecars. A host-side
        # snapshot cannot safely include a WAL that lives only in the container.
        if db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal":
            raise RuntimeError("Single-file production DB mount cannot safely deploy in WAL mode")
        # Count rather than export prompts/keys; orphaned markers excluded.
        active += db.execute(
            "SELECT count(*) FROM ActiveRequests WHERE recovered_at IS NULL "
            "AND (lease_expires_at > ? OR lease_expires_at IS NULL)", (time.time(),)
        ).fetchone()[0]
    queue = json_get("/admin/api/compute/queue")
    values = [active, *(queue[k] for k in ("waiting", "reserved", "prefetch_reserved"))]
    if any(type(n) is not int or n < 0 for n in values):
        raise RuntimeError("Invalid drain counters")
    print(mode, sum(values))


def verify():
    if json.loads(get("/")).get("status") != "ok":
        raise RuntimeError("Service is not healthy")
    if b"Free provider API keys" not in get("/admin/config", auth()):
        raise RuntimeError("Admin config UI missing")
    if not isinstance(json_get("/admin/api/compute/nodes").get("nodes"), list):
        raise RuntimeError("Invalid compute registry")
    if not isinstance(json_get("/admin/api/compute/model-policy").get("models"), list):
        raise RuntimeError("Invalid compute policy")
    live = json_get("/admin/logs/live?after_id=2147483647&limit=1")
    if not isinstance(live["running"], list) or not isinstance(live["recovered"], list):
        raise RuntimeError("Invalid live tracking snapshot")
    if any(row.get("running") is not True or row.get("status") != "running" for row in live["running"]):
        raise RuntimeError("Invalid running status")
    if any(row.get("running") is not False or row.get("status") != "tracking_interrupted"
           or row.get("status_code") is not None or row.get("ended_at") is not None
           for row in live["recovered"]):
        raise RuntimeError("Invalid recovered status")
    with sqlite3.connect("file:/app/app.db?mode=ro", uri=True, timeout=5) as db:
        row = db.execute("SELECT key FROM API_Keys ORDER BY id LIMIT 1").fetchone()
    if row:
        models = json.loads(get("/v1/models", "Bearer " + row[0]))
        if models.get("object") != "list" or not isinstance(models.get("data"), list):
            raise RuntimeError("Invalid authenticated model list")
    else:
        try:
            get("/v1/models", "Bearer invalid-deploy-healthcheck-key")
        except HTTPError as exc:
            if exc.code != 401:
                raise
        else:
            raise RuntimeError("Invalid key accepted")
    print("PASS: health, admin config, compute registry/policy, live tracking and models")


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["drain"]:
            drain_counts()
        else:
            verify()
    except Exception as exc:
        print("Release health check failed: " + type(exc).__name__, file=sys.stderr)
        raise SystemExit(1)
