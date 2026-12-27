"""Bounded host-controlled deployment admission fence (single proxy process)."""
from __future__ import annotations

import json
import time
from pathlib import Path

from fastapi import Depends
from starlette.responses import JSONResponse


class ReleaseDrain:
    def __init__(self, path: Path):
        self.path = path
        self.active = 0

    def draining(self):
        try:
            if self.path.stat().st_size > 1024:
                return False
            data = json.loads(self.path.read_text())
            expires = data.get("expires")
            return type(expires) in (float, int) and 0 < expires - time.time() <= 900
        except (OSError, ValueError, AttributeError):
            return False

    def status(self):
        return {"draining": self.draining(), "active_mutations": self.active}


class DrainMiddleware:
    def __init__(self, app, state):
        self.app, self.state = app, state

    async def __call__(self, scope, receive, send):
        # Keep GET health checks and existing worker WSS connections reachable.
        if scope["type"] != "http" or scope["method"] in ("GET", "HEAD", "OPTIONS"):
            await self.app(scope, receive, send)
            return
        if self.state.draining():
            response = JSONResponse(
                {"error": {"message": "Proxy deployment in progress; retry shortly.",
                           "type": "service_unavailable", "code": "deployment_draining"}},
                status_code=503, headers={"Retry-After": "30", "Cache-Control": "no-store"},
            )
            await response(scope, receive, send)
            return
        # No await between the fence check and increment in the single ASGI loop.
        self.state.active += 1
        try:
            await self.app(scope, receive, send)
        finally:
            self.state.active -= 1


def install(core):
    state = ReleaseDrain(core.BASE_DIR / "cache" / ".release-drain.json")
    core.app.add_middleware(DrainMiddleware, state=state)

    @core.app.get("/admin/api/release/drain", dependencies=[Depends(core.verify_admin)])
    async def drain_status():
        return JSONResponse(state.status(), headers={"Cache-Control": "no-store"})
