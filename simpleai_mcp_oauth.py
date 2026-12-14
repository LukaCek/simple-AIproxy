"""OAuth 2.1 authorization-code + PKCE for the SimpleAI remote MCP server.

Designed for a single-owner SimpleAI Proxy with existing Basic-auth admin.
Uses public OAuth clients via RFC 7591 Dynamic Client Registration (ChatGPT
compatible). Secrets/codes/tokens are SHA256 hashed in persistent SQLite.
Explicit, CSRF-protected consent; one-time codes; rotating refresh tokens;
no client-credentials grant, no implicit flow and no token forwarding.

The issuer and resource are FIXED HTTPS URLs, never derived from Host or
untrusted X-Forwarded-* headers. OAuth does not bypass MCP scope checks.
"""
from __future__ import annotations

from collections import deque
from threading import Lock
import base64
import hashlib
import html
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
import uuid
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, HTTPException, Request

import mcp_prompt_read
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

router = APIRouter(include_in_schema=False)
_core = None
READ = "simpleai:read"
OPERATE = "simpleai:operate"
OFFLINE = "offline_access"
SCOPES = frozenset((READ, OPERATE, OFFLINE))
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 86400
CODE_TTL = 300
PENDING_TTL = 600
CLIENT_LIMIT = 1000
AUTH_MAX_BYTES = 4096
_REGISTER_LOCK = Lock()
_REGISTER_ATTEMPTS: dict[str, deque[float]] = {}
DEFAULT_ISSUER = "https://aiproxy.cekluka.com"


def issuer() -> str:
    value = os.getenv("SIMPLEAI_MCP_OAUTH_ISSUER", DEFAULT_ISSUER).rstrip("/")
    split = urlsplit(value)
    if (split.scheme != "https" or not split.hostname or split.username or
            split.password or split.query or split.fragment or split.path or
            split.port not in (None, 443)):
        raise RuntimeError("MCP OAuth issuer must be an HTTPS origin without path")
    return value


def resource() -> str:
    return issuer() + "/mcp"


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _db():
    if _core is None:
        raise RuntimeError("MCP OAuth is not installed")
    return _core.get_db_connection()


def setup() -> None:
    with _db() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS MCPOAuthClients (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            redirect_uris TEXT NOT NULL,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS MCPOAuthPending (
            id TEXT PRIMARY KEY,
            csrf_hash TEXT NOT NULL,
            client_id TEXT NOT NULL,
            redirect_uri TEXT NOT NULL,
            state TEXT NOT NULL,
            scope TEXT NOT NULL,
            resource TEXT NOT NULL,
            challenge TEXT NOT NULL,
            expires_at INTEGER NOT NULL,
            consumed INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS MCPOAuthCodes (
            code_hash TEXT PRIMARY KEY,
            client_id TEXT NOT NULL,
            redirect_uri TEXT NOT NULL,
            scope TEXT NOT NULL,
            resource TEXT NOT NULL,
            challenge TEXT NOT NULL,
            expires_at INTEGER NOT NULL,
            consumed INTEGER NOT NULL DEFAULT 0,
            refresh_enabled INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS MCPOAuthAccess (
            token_hash TEXT PRIMARY KEY,
            client_id TEXT NOT NULL,
            scope TEXT NOT NULL,
            audience TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            revoked INTEGER NOT NULL DEFAULT 0,
            family TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS MCPOAuthRefresh (
            token_hash TEXT PRIMARY KEY,
            client_id TEXT NOT NULL,
            scope TEXT NOT NULL,
            audience TEXT NOT NULL,
            family TEXT NOT NULL,
            expires_at INTEGER NOT NULL,
            revoked INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_mcp_oauth_access_family
            ON MCPOAuthAccess(family);
        CREATE INDEX IF NOT EXISTS idx_mcp_oauth_refresh_family
            ON MCPOAuthRefresh(family);
        """)
        # Upgrade existing databases without invalidating currently connected
        # clients or any tokens. Older in-flight codes still work as before.
        columns = {row["name"] for row in db.execute("PRAGMA table_info(MCPOAuthCodes)")}
        if "refresh_enabled" not in columns:
            db.execute("ALTER TABLE MCPOAuthCodes ADD COLUMN refresh_enabled "
                       "INTEGER NOT NULL DEFAULT 0")


def challenge_header(error: str = "invalid_token", scope: str = READ + " " + OPERATE + " " + OFFLINE) -> str:
    # Advertise both available privileges plus offline_access for long-lived
    # ChatGPT connections using rotating refresh tokens. Every permission
    # remains subject to explicit OAuth consent; read is the safe default.
    # MCP clients prioritize the 401 challenge's scope over scopes_supported.
    # A READ-only initial challenge made ChatGPT request only simpleai:read,
    # which meant the consent page could never offer operate. The user must
    # still explicitly select/approve operate; the consent default is READ.
    # Tool-level step-up challenges continue requesting only OPERATE.
    # All values below are fixed constants; never reflect a client's scope.
    return ('Bearer resource_metadata="' + issuer() +
            '/.well-known/oauth-protected-resource", error="' + error +
            '", error_description="Connect your SimpleAI Proxy account to continue", '
            'scope="' + scope + '"')


def _json(data: dict, status: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status, headers={
        "Cache-Control": "no-store", "Pragma": "no-cache",
        "X-Content-Type-Options": "nosniff"})


def _oauth_error(code: str, status: int = 400) -> JSONResponse:
    return _json({"error": code}, status)


def _audit_failure(code: str) -> None:
    """Persist only a fixed diagnostic reason, never OAuth secrets or tokens."""
    import simpleai_mcp_logging as diagnostics
    diagnostics.record("mcp_oauth", "warning", code)


def _valid_redirect(uri: object) -> bool:
    if not isinstance(uri, str) or not 10 <= len(uri) <= 512:
        return False
    try:
        u = urlsplit(uri)
        if (not u.netloc or not u.hostname or u.username or u.password or
                u.fragment or "\\" in uri or any(ord(ch) < 33 for ch in uri)):
            return False
        _ = u.port  # Reject malformed non-numeric and oversized port strings.
        # RFC 8252 loopback exception for native MCP clients.
        if u.scheme == "http":
            return u.hostname in ("127.0.0.1", "::1", "localhost")
        return u.scheme == "https"
    except ValueError:
        return False


def _parse_scopes(raw: object) -> set[str]:
    if not isinstance(raw, str) or len(raw) > 256:
        raise ValueError("Invalid scope")
    values = set(raw.split()) if raw.strip() else {READ}
    if not values or not values <= SCOPES:
        raise ValueError("Unsupported OAuth scope")
    if OPERATE in values:
        values.add(READ)
    return values


def _validate_client(client_id: str, redirect_uri: str):
    if not isinstance(client_id, str) or len(client_id) > 200:
        raise ValueError("Invalid client_id")
    with _db() as db:
        client = db.execute(
            "SELECT id,name,redirect_uris FROM MCPOAuthClients WHERE id=?",
            (client_id,)).fetchone()
    if not client or redirect_uri not in json.loads(client["redirect_uris"]):
        raise ValueError("Unregistered OAuth client or redirect URI")
    return client


async def _body_form(req: Request, limit: int = AUTH_MAX_BYTES) -> dict:
    if req.headers.get("content-type", "").split(";")[0].strip().lower() != "application/x-www-form-urlencoded":
        raise ValueError("Expected application/x-www-form-urlencoded")
    body = await req.body()
    if len(body) > limit:
        raise ValueError("Request too large")
    fields = parse_qs(body.decode("utf-8"), keep_blank_values=True, max_num_fields=24)
    if any(len(values) != 1 for values in fields.values()):
        raise ValueError("Duplicate form parameter")
    return {k: v[0] for k, v in fields.items()}


def _same_origin_post(req: Request) -> bool:
    """Reject *explicitly foreign* origins; never depend on optional headers.

    Privacy browsers (including Brave) can suppress Origin and Referer on
    form POST, especially with the consent page's no-referrer policy.
    Requiring one of those optional headers incorrectly blocks legitimate
    users. The authorization decision still requires an authenticated admin,
    an unguessable one-time form ID and a SHA256-checked CSRF secret bound to
    that pending request, with a short expiry and atomic consumption.
    """
    origin = req.headers.get("origin", "").strip()
    if origin and origin != "null":
        return origin == issuer()
    # A literal Origin: null can be emitted by privacy-aware clients. It is
    # not proof of trust; only the one-time CSRF-bound consent is.
    referer = req.headers.get("referer", "").strip()
    if referer:
        try:
            parsed = urlsplit(referer)
        except ValueError:
            return False
        expected = urlsplit(issuer())
        if (parsed.scheme != expected.scheme or parsed.netloc != expected.netloc
                or parsed.path != "/oauth/authorize"):
            return False
    return True


def _admin_verified(req: Request) -> None:
    import simpleai_mcp
    simpleai_mcp._admin_dependency(req)


def _gc(db, now: int) -> None:
    db.execute("DELETE FROM MCPOAuthPending WHERE expires_at<?", (now,))
    db.execute("DELETE FROM MCPOAuthCodes WHERE expires_at<?", (now,))
    db.execute("DELETE FROM MCPOAuthAccess WHERE expires_at<?", (now - 86400,))
    db.execute("DELETE FROM MCPOAuthRefresh WHERE expires_at<?", (now - 86400,))
    # Unapproved DCR records older than a week can no longer block new
    # connections forever; preserve identities with OAuth grant history.
    db.execute("""DELETE FROM MCPOAuthClients
        WHERE created_at<? AND id NOT IN
        (SELECT DISTINCT client_id FROM MCPOAuthAccess)""", (now - 7*86400,))


@router.get("/.well-known/oauth-protected-resource")
@router.get("/.well-known/oauth-protected-resource/mcp")
async def protected_resource_metadata():
    return _json({
        "resource": resource(),
        "authorization_servers": [issuer()],
        "scopes_supported": [READ, OPERATE],
        "bearer_methods_supported": ["header"],
        "resource_name": "SimpleAI Proxy MCP",
    })


@router.get("/.well-known/oauth-authorization-server")
async def authorization_server_metadata():
    base = issuer()
    return _json({
        "issuer": base,
        # Public, non-secret release marker: allows deployment checks to verify
        # that the external Nginx Proxy Manager route serves current MCP code.
        "simpleai_consent_revision": "idempotent-v2",
        "authorization_response_iss_parameter_supported": True,
        "authorization_endpoint": base + "/oauth/authorize",
        "token_endpoint": base + "/oauth/token",
        "registration_endpoint": base + "/oauth/register",
        "revocation_endpoint": base + "/oauth/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": [READ, OPERATE, OFFLINE],
    })


def _register_rate_check(req: Request) -> bool:
    # Do not trust proxy-supplied X-Forwarded-For without an explicit trusted
    # proxy configuration. Rate-limit the actual TCP peer instead.
    peer = req.client.host if req.client else "unknown"
    now = time.monotonic()
    with _REGISTER_LOCK:
        queue = _REGISTER_ATTEMPTS.setdefault(peer, deque())
        while queue and queue[0] < now - 3600:
            queue.popleft()
        if len(queue) >= 30:
            return False
        queue.append(now)
        if len(_REGISTER_ATTEMPTS) > 200:
            for key in list(_REGISTER_ATTEMPTS)[:100]:
                if not _REGISTER_ATTEMPTS[key] or _REGISTER_ATTEMPTS[key][-1] < now - 3600:
                    _REGISTER_ATTEMPTS.pop(key, None)
    return True


@router.post("/oauth/register")
async def register_client(req: Request):
    if not _register_rate_check(req):
        return _oauth_error("slow_down", 429)
    if req.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        return _oauth_error("invalid_client_metadata", 415)
    raw = await req.body()
    if len(raw) > 4096:
        return _oauth_error("invalid_client_metadata")
    try:
        data = json.loads(raw)
    except ValueError:
        return _oauth_error("invalid_client_metadata")
    if not isinstance(data, dict):
        return _oauth_error("invalid_client_metadata")
    name = data.get("client_name", "MCP client")
    redirects = data.get("redirect_uris")
    auth_method = data.get("token_endpoint_auth_method", "none")
    grants = data.get("grant_types", ["authorization_code", "refresh_token"])
    responses = data.get("response_types", ["code"])
    if (not isinstance(name, str) or not 1 <= len(name) <= 90 or
            not isinstance(redirects, list) or not 1 <= len(redirects) <= 8 or
            len(redirects) != len(set(str(x) for x in redirects)) or
            any(not _valid_redirect(u) for u in redirects) or
            auth_method != "none" or
            not isinstance(grants, list) or not set(grants) <= {"authorization_code","refresh_token"} or
            "authorization_code" not in grants or
            responses != ["code"]):
        return _oauth_error("invalid_client_metadata")
    setup()
    now = int(time.time())
    client_id = "simpleai_client_" + secrets.token_urlsafe(28)
    with _db() as db:
        _gc(db, now)
        count = db.execute("SELECT COUNT(*) FROM MCPOAuthClients").fetchone()[0]
        if count >= CLIENT_LIMIT:
            return _oauth_error("registration_not_supported", 429)
        db.execute("INSERT INTO MCPOAuthClients(id,name,redirect_uris,created_at) VALUES(?,?,?,?)",
                   (client_id, name, json.dumps(redirects), now))
    return _json({
        "client_id": client_id, "client_id_issued_at": now,
        "client_name": name, "redirect_uris": redirects,
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
    }, 201)


def _consent_code(attempt_id: str, csrf: str) -> str:
    """Recreate the same cryptographically random one-use code on POST retry.

    The database contains only SHA256(code) and SHA256(CSRF). The high-entropy
    *plaintext* CSRF is held by the original browser form, not by SQLite.
    Therefore replay does not issue another grant and a database reader cannot
    derive the original code.
    """
    digest = hmac.new(csrf.encode("ascii"),
                      ("simpleai-mcp-consent-v1:" + attempt_id).encode("ascii"),
                      hashlib.sha256).digest()
    return "simpleai_code_" + base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _callback_redirect(uri: str, query: dict) -> RedirectResponse:
    separator = "&" if "?" in uri else "?"
    return RedirectResponse(uri + separator + urlencode(query),
                            status_code=303, headers={
                                "Cache-Control": "no-store",
                                "Referrer-Policy": "no-referrer"})


@router.get("/oauth/authorize", response_class=HTMLResponse)
async def authorize(req: Request):
    # OAuth must use the canonical public issuer, regardless of NPM aliases
    # or mobile in-app browsers. An alternate hostname can display the
    # consent form but would make the strict same-origin CSP block its POST.
    # Redirect to the fixed trusted issuer BEFORE creating any pending state;
    # never use an untrusted Host header as the redirect destination.
    expected_host = urlsplit(issuer()).hostname
    requested_host = (req.url.hostname or "").lower()
    if requested_host not in (expected_host, "testserver", "localhost", "127.0.0.1"):
        query_string = str(req.url.query)
        destination = issuer() + "/oauth/authorize"
        if query_string:
            destination += "?" + query_string
        return RedirectResponse(destination, status_code=302, headers={
            "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
    _admin_verified(req)
    values = dict(req.query_params)
    client_id = values.get("client_id", "")
    redirect_uri = values.get("redirect_uri", "")
    try:
        client = _validate_client(client_id, redirect_uri)
        scopes = _parse_scopes(values.get("scope", READ))
        state = values.get("state", "")
        challenge = values.get("code_challenge", "")
        if (values.get("response_type") != "code" or
                values.get("code_challenge_method") != "S256" or
                not re.fullmatch(r"[A-Za-z0-9_-]{43}", challenge) or
                not 8 <= len(state) <= 256 or
                values.get("resource") != resource()):
            raise ValueError("Invalid OAuth authorization request")
    except ValueError as exc:
        # Never redirect to an unverified callback.
        return HTMLResponse("Invalid OAuth authorization request", status_code=400)
    # Brave/Chromium applies CSP form-action to POST 303 redirects as well as
    # to the initial HTML form action. Redirecting to the user's approved
    # ChatGPT/MCP callback is blocked by "form-action 'self'" unless that
    # verified callback origin is explicitly present in the policy.
    callback = urlsplit(redirect_uri)
    if not re.fullmatch(r"(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?",
                        callback.netloc):
        return HTMLResponse("Invalid OAuth callback host", status_code=400)
    callback_origin = callback.scheme + "://" + callback.netloc

    now = int(time.time())
    nonce = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(32)
    with _db() as db:
        _gc(db, now)
        db.execute("""INSERT INTO MCPOAuthPending
            (id,csrf_hash,client_id,redirect_uri,state,scope,resource,challenge,expires_at)
            VALUES(?,?,?,?,?,?,?,?,?)""",
            (nonce, _hash(csrf), client_id, redirect_uri, state,
             " ".join(sorted(scopes)), resource(), challenge, now + PENDING_TTL))
    def esc(v): return html.escape(str(v), quote=True)
    read_only = READ in scopes
    wants_operate = OPERATE in scopes
    wants_offline = OFFLINE in scopes
    choices = (('<option value="read" selected>Read-only diagnostics</option>' +
                '<option value="operate">Read and manage models/workers/groups</option>')
               if wants_operate else '<option value="read">Read-only diagnostics</option>')
    page = f"""<!doctype html><html><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <meta name="referrer" content="no-referrer">
    <title>Authorize SimpleAI MCP</title>
    <style>body{{font:16px system-ui;margin:3rem auto;max-width:620px;
      padding:0 1.5rem;background:#f6f8fb;color:#172234}}
      section{{background:white;padding:2rem;border:1px solid #dae1ec;border-radius:16px}}
      label,select,button{{display:block;margin-top:1rem}}
      select{{padding:.6rem;max-width:100%}}
      button{{padding:.7rem 1.4rem;border:0;border-radius:8px;cursor:pointer}}
      button.approve{{background:#173956;color:white}}
      small{{color:#516070;overflow-wrap:anywhere}}</style></head><body>
    <section><h1>Connect an MCP client to SimpleAI Proxy</h1>
      <p><strong>{esc(client['name'])}</strong> is requesting access to the
      private SimpleAI Proxy administration interface.</p>
      <p>After approval, this client can query your worker diagnostics and
      routing state. Operate access can change models and use provider credits.</p>
      <small>Callback: {esc(redirect_uri)}</small>
      <form id="mcp-consent-form" action="/oauth/authorize" method="post">
        <input type="hidden" name="authorization_request_id" value="{esc(nonce)}">
        <input type="hidden" name="csrf" value="{esc(csrf)}">
        <label>Permissions<select name="permission">{choices}</select></label>
        <label><input type="checkbox" name="remember_connection" value="yes" checked>
          Keep this MCP connection signed in (renewable 30-day refresh token)</label>
        <p><small>Allows a rotating, revocable refresh token instead of
          requiring a new browser login whenever the one-hour access token
          expires. Each refresh token expires after 30 days without renewal,
          and is replaced on use until revoked. This does not add management
          permissions.
          {'Your client explicitly requested offline_access.' if wants_offline else 'Your client did not explicitly request offline_access; you can still approve a renewable login here.'}</small></p>
        <button class="approve" type="submit" name="decision" value="approve">Authorize</button>
        <button type="submit" name="decision" value="deny">Deny</button>
      </form></section>
    </body></html>"""
    return HTMLResponse(page, headers={
        "Cache-Control": "no-store", "Content-Security-Policy":
        f"default-src 'none'; style-src 'unsafe-inline'; form-action 'self' {callback_origin}; frame-ancestors 'none'; base-uri 'none'",
        "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY"})


@router.post("/oauth/authorize")
async def authorize_decision(req: Request):
    _admin_verified(req)
    import simpleai_mcp_logging as diagnostics
    diagnostics.record("mcp_oauth", "info", "consent_post_received")
    if not _same_origin_post(req):
        _audit_failure("consent_origin_rejected")
        raise HTTPException(403, "Invalid consent origin")
    try:
        data = await _body_form(req)
    except (ValueError, UnicodeError):
        return HTMLResponse("Invalid OAuth consent request", status_code=400)
    attempt_id = data.get("authorization_request_id", "")
    csrf = data.get("csrf", "")
    decision = data.get("decision", "")
    permission = data.get("permission", "")
    remember = data.get("remember_connection", "")
    if (not re.fullmatch(r"[A-Za-z0-9_-]{32,64}", attempt_id) or
            not re.fullmatch(r"[A-Za-z0-9_-]{32,64}", csrf) or
            decision not in ("approve","deny") or
            permission not in ("read","operate") or
            remember not in ("", "yes")):
        return HTMLResponse("Invalid OAuth consent", status_code=400)
    now = int(time.time())
    with _db() as db:
        # The UPDATE is atomic even under two concurrent browser submissions.
        row = db.execute("SELECT * FROM MCPOAuthPending WHERE id=?", (attempt_id,)).fetchone()
        if not row:
            _audit_failure("consent_request_unknown")
            return HTMLResponse("Authorization request not found. Restart connection in ChatGPT.", status_code=400)
        if row["expires_at"] <= now:
            _audit_failure("consent_request_expired")
            return HTMLResponse("Authorization request expired. Restart connection in ChatGPT.", status_code=400)
        # Never disclose the prior approval state before verifying the same
        # authenticated admin and the original unpredictable CSRF secret.
        if not secrets.compare_digest(row["csrf_hash"], _hash(csrf)):
            _audit_failure("consent_csrf_invalid")
            return HTMLResponse("Invalid authorization form. Restart connection in ChatGPT.", status_code=400)
        if row["consumed"]:
            code = _consent_code(attempt_id, csrf)
            issued = db.execute(
                "SELECT consumed,expires_at FROM MCPOAuthCodes WHERE code_hash=?",
                (_hash(code),)).fetchone()
            if issued and not issued["consumed"] and issued["expires_at"] > now:
                # A duplicate consent POST before redemption must not create
                # a second code: repeat the same redirect to the same client.
                import simpleai_mcp_logging as diagnostics
                diagnostics.record("mcp_oauth", "info", "consent_replay_redirected")
                return _callback_redirect(row["redirect_uri"], {
                    "code": code, "state": row["state"], "iss": issuer()})
            # When the original code is already redeemed or expired, do not
            # send the user to ChatGPT with a spent code.
            import simpleai_mcp_logging as diagnostics
            diagnostics.record("mcp_oauth", "info", "consent_replay_after_completion")
            return HTMLResponse(
                "This authorization has already been completed. Return to "
                "ChatGPT to finish connecting. If it still fails, start a "
                "new connection from ChatGPT.", status_code=200,
                headers={"Cache-Control": "no-store"})
        original = set(row["scope"].split())
        if permission == "operate" and OPERATE not in original:
            return HTMLResponse("Operation scope not requested", status_code=400)
        updated = db.execute("UPDATE MCPOAuthPending SET consumed=1 WHERE id=? AND consumed=0",
                             (attempt_id,))
        if updated.rowcount != 1:
            return HTMLResponse("Authorization already used", status_code=400)
        if decision == "deny":
            target = row["redirect_uri"]
            query = {"error": "access_denied", "state": row["state"], "iss": issuer()}
        else:
            code = _consent_code(attempt_id, csrf)
            granted = {READ} if permission == "read" else {READ,OPERATE}
            # The owner explicitly approves persistent login even if a
            # public OAuth client omitted the optional offline_access scope.
            # RFC 6749 allows authorization servers to issue refresh tokens
            # without an offline_access scope. Never grant extra tools.
            if remember == "yes" and OFFLINE in original:
                granted.add(OFFLINE)
            db.execute("""INSERT INTO MCPOAuthCodes
                (code_hash,client_id,redirect_uri,scope,resource,challenge,
                 expires_at,refresh_enabled)
                VALUES(?,?,?,?,?,?,?,?)""",
                (_hash(code),row["client_id"],row["redirect_uri"],
                 " ".join(sorted(granted)),row["resource"],row["challenge"],
                 now + CODE_TTL, int(remember == "yes")))
            target = row["redirect_uri"]
            query = {"code": code, "state": row["state"], "iss": issuer()}
    diagnostics.record("mcp_oauth", "info",
                       "consent_approved_redirected" if decision == "approve"
                       else "consent_denied_redirected")
    return _callback_redirect(target, query)


def _new_tokens(db, client_id: str, scope: str, family: str, now: int,
                *, allow_refresh: bool = False) -> dict:
    access = "simpleai_oauth_" + secrets.token_urlsafe(36)
    db.execute("""INSERT INTO MCPOAuthAccess
        (token_hash,client_id,scope,audience,created_at,expires_at,family)
        VALUES(?,?,?,?,?,?,?)""",
        (_hash(access), client_id, scope, resource(), now, now+ACCESS_TTL, family))
    result = {"access_token": access,"token_type":"Bearer","expires_in":ACCESS_TTL,
              "scope":scope}
    if allow_refresh or OFFLINE in scope.split():
        refresh = "simpleai_refresh_" + secrets.token_urlsafe(36)
        db.execute("""INSERT INTO MCPOAuthRefresh
            (token_hash,client_id,scope,audience,family,expires_at)
            VALUES(?,?,?,?,?,?)""",
            (_hash(refresh),client_id,scope,resource(),family,now+REFRESH_TTL))
        result["refresh_token"] = refresh
    return result


@router.post("/oauth/token")
async def token_exchange(req: Request):
    try:
        data = await _body_form(req)
    except (ValueError, UnicodeError):
        return _oauth_error("invalid_request")
    client_id = data.get("client_id")
    requested_resource = data.get("resource")
    grant_type = data.get("grant_type")
    if not isinstance(client_id, str):
        _audit_failure("token_client_id_missing")
        return _oauth_error("invalid_request")
    if requested_resource is not None and requested_resource != resource():
        _audit_failure("token_resource_mismatch")
        return _oauth_error("invalid_request")
    # Clients SHOULD echo RFC 8707 resource at the token endpoint, but some
    # public OAuth clients omit this optional form field in the code exchange.
    # The authorization request REQUIRED our exact MCP resource, and each
    # one-time code stores that audience. We verify it below before issuing a
    # token; accepting omitted resource cannot broaden the token audience.
    if grant_type == "authorization_code" and requested_resource is None:
        _audit_failure("code_exchange_resource_omitted")
    if any(k in data for k in ("client_secret","client_assertion")):
        return _oauth_error("invalid_client",401)
    now = int(time.time())
    setup()
    if grant_type == "authorization_code":
        code = data.get("code","")
        verifier = data.get("code_verifier","")
        redirect = data.get("redirect_uri","")
        if (not code.startswith("simpleai_code_") or
                not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier) or
                not _valid_redirect(redirect)):
            _audit_failure("authorization_code_parameters_invalid")
            return _oauth_error("invalid_grant")
        actual = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        with _db() as db:
            row = db.execute("SELECT * FROM MCPOAuthCodes WHERE code_hash=?",(_hash(code),)).fetchone()
            failure = (
                "authorization_code_not_found" if not row else
                "authorization_code_reused" if row["consumed"] else
                "authorization_code_expired" if row["expires_at"] <= now else
                "authorization_code_client_mismatch" if row["client_id"] != client_id else
                "authorization_code_redirect_mismatch" if row["redirect_uri"] != redirect else
                "authorization_code_audience_mismatch" if row["resource"] != resource() else
                "authorization_code_pkce_mismatch" if not secrets.compare_digest(row["challenge"], actual) else
                None
            )
            if failure:
                _audit_failure(failure)
                return _oauth_error("invalid_grant")
            updated = db.execute("UPDATE MCPOAuthCodes SET consumed=1 "
                                 "WHERE code_hash=? AND consumed=0",(_hash(code),))
            if updated.rowcount != 1:
                _audit_failure("authorization_code_concurrent_reuse")
                return _oauth_error("invalid_grant")
            refresh_allowed = bool(row["refresh_enabled"]) or OFFLINE in row["scope"].split()
            credentials = _new_tokens(db, client_id, row["scope"],
                                      uuid.uuid4().hex, now,
                                      allow_refresh=refresh_allowed)
            result = _json(credentials)
            import simpleai_mcp_logging as diagnostics
            diagnostics.record("mcp_oauth", "info", "authorization_code_exchange_succeeded")
            diagnostics.record("mcp_oauth", "info", "refresh_issued"
                               if "refresh_token" in credentials else "refresh_not_issued")
            return result
    if grant_type == "refresh_token":
        refresh = data.get("refresh_token","")
        if not isinstance(refresh,str) or not refresh.startswith("simpleai_refresh_"):
            _audit_failure("refresh_token_invalid_format")
            return _oauth_error("invalid_grant")
        with _db() as db:
            row = db.execute("SELECT * FROM MCPOAuthRefresh WHERE token_hash=?",
                             (_hash(refresh),)).fetchone()
            failure = (
                "refresh_token_not_found" if not row else
                "refresh_token_reused_or_revoked" if row["revoked"] else
                "refresh_token_expired" if row["expires_at"] <= now else
                "refresh_token_client_mismatch" if row["client_id"] != client_id else
                "refresh_token_audience_mismatch" if row["audience"] != resource() else
                None
            )
            if failure:
                _audit_failure(failure)
                return _oauth_error("invalid_grant")
            updated = db.execute("UPDATE MCPOAuthRefresh SET revoked=1 "
                                 "WHERE token_hash=? AND revoked=0",(_hash(refresh),))
            if updated.rowcount != 1:
                _audit_failure("refresh_token_concurrent_reuse")
                return _oauth_error("invalid_grant")
            tokens = _new_tokens(db,client_id,row["scope"],row["family"],now,
                                 allow_refresh=True)
            import simpleai_mcp_logging as diagnostics
            diagnostics.record("mcp_oauth", "info", "refresh_exchange_succeeded")
            return _json(tokens)
    return _oauth_error("unsupported_grant_type")


@router.post("/oauth/revoke")
async def revoke(req: Request):
    try:
        data = await _body_form(req)
    except (ValueError, UnicodeError):
        return _oauth_error("invalid_request")
    client_id = data.get("client_id","")
    value = data.get("token","")
    if not isinstance(value,str) or len(value)>256 or not isinstance(client_id,str):
        return _oauth_error("invalid_request")
    h = _hash(value)
    with _db() as db:
        # A public client may revoke only a token it owns. Avoid leaking
        # whether another client's token exists.
        db.execute("UPDATE MCPOAuthAccess SET revoked=1 WHERE token_hash=? AND client_id=?",
                   (h,client_id))
        db.execute("UPDATE MCPOAuthRefresh SET revoked=1 WHERE token_hash=? AND client_id=?",
                   (h,client_id))
    return Response(status_code=200,headers={"Cache-Control":"no-store"})


@router.get("/admin/api/mcp/oauth/diagnostics")
async def admin_oauth_diagnostics(req: Request):
    """Admin-only failure categories to troubleshoot browser MCP linking."""
    _admin_verified(req)
    import simpleai_mcp_logging as logs
    entries = [event for event in logs.events(limit=200)["events"]
               if event.get("component") == "mcp_oauth"]
    # Every record already has fixed safe fields. Never disclose authorization
    # codes, CSRF secrets, access/refresh tokens, or callback URLs.
    return _json({"events": entries[:60],
                  "note": "Privacy-safe OAuth codes only; no credentials are recorded"})


@router.get("/admin/api/mcp/oauth/connections")
async def admin_connections(req: Request):
    _admin_verified(req)
    setup()
    with _db() as db:
        mcp_prompt_read.setup(db)
        rows=db.execute("""
            SELECT c.id,c.name,g.api_key_id AS prompt_api_key_id,g.expires_at AS prompt_expires_at,
                   MAX(t.created_at) AS last_granted,
                   MAX(t.expires_at) AS access_expires,
                   SUM(CASE WHEN t.revoked=0 AND t.expires_at>? THEN 1 ELSE 0 END)
                     AS active_access_tokens
            FROM MCPOAuthClients c JOIN MCPOAuthAccess t ON c.id=t.client_id
            LEFT JOIN MCPOAuthPromptGrants g ON g.client_id=c.id AND g.expires_at>?
            GROUP BY c.id ORDER BY last_granted DESC LIMIT 100
        """,(int(time.time()),int(time.time()))).fetchall()
    return _json({"connections":[dict(row) for row in rows]})


@router.post("/admin/api/mcp/oauth/connections/{client_id}/prompt-access")
async def admin_prompt_access(req: Request, client_id: str):
    _admin_verified(req)
    import simpleai_mcp
    simpleai_mcp._require_admin_action(req)
    if not mcp_prompt_read.CLIENT_ID.fullmatch(client_id):
        raise HTTPException(400, "Invalid connection ID")
    try:
        data = await req.json()
    except ValueError as exc:
        raise HTTPException(400, "Invalid prompt access request") from exc
    if not isinstance(data, dict) or set(data) != {"api_key_id"}:
        raise HTTPException(400, "Provide one chat API key ID or null to revoke")
    key_id = data["api_key_id"]
    if key_id is not None and (type(key_id) is not int or not 1 <= key_id <= 2**63 - 1):
        raise HTTPException(400, "Invalid chat API key ID")
    with _db() as db:
        mcp_prompt_read.setup(db)
        if key_id is None:
            db.execute("DELETE FROM MCPOAuthPromptGrants WHERE client_id=?", (client_id,))
            return _json({"revoked": True})
        now = int(time.time())
        if not db.execute("SELECT 1 FROM MCPOAuthAccess WHERE client_id=? AND revoked=0 AND expires_at>?",
                          (client_id, now)).fetchone():
            raise HTTPException(404, "No active OAuth connection")
        if not db.execute("SELECT 1 FROM API_Keys WHERE id=?", (key_id,)).fetchone():
            raise HTTPException(404, "Chat API key not found")
        expires = now + 86400
        db.execute("""INSERT INTO MCPOAuthPromptGrants(client_id,api_key_id,expires_at) VALUES (?,?,?)
                      ON CONFLICT(client_id) DO UPDATE SET api_key_id=excluded.api_key_id,expires_at=excluded.expires_at""",
                   (client_id, key_id, expires))
    return _json({"api_key_id": key_id, "expires_at": expires})


@router.post("/admin/api/mcp/oauth/connections/{client_id}/revoke")
async def admin_revoke_connection(req: Request, client_id: str):
    _admin_verified(req)
    import simpleai_mcp
    simpleai_mcp._require_admin_action(req)
    if not re.fullmatch(r"simpleai_client_[A-Za-z0-9_-]{20,100}",client_id):
        raise HTTPException(400,"Invalid connection ID")
    with _db() as db:
        row=db.execute("SELECT id FROM MCPOAuthClients WHERE id=?",(client_id,)).fetchone()
        if not row:
            raise HTTPException(404,"OAuth connection not found")
        db.execute("UPDATE MCPOAuthAccess SET revoked=1 WHERE client_id=?",(client_id,))
        db.execute("UPDATE MCPOAuthRefresh SET revoked=1 WHERE client_id=?",(client_id,))
        db.execute("DELETE FROM MCPOAuthPending WHERE client_id=?",(client_id,))
        db.execute("DELETE FROM MCPOAuthCodes WHERE client_id=?",(client_id,))
        mcp_prompt_read.setup(db)
        db.execute("DELETE FROM MCPOAuthPromptGrants WHERE client_id=?", (client_id,))
    return _json({"revoked":True,"client_id":client_id})


def validate_access(token: str) -> dict | None:
    if not isinstance(token,str) or not re.fullmatch(r"simpleai_oauth_[A-Za-z0-9_-]{30,128}",token):
        return None
    setup()
    with _db() as db:
        row = db.execute("SELECT token_hash,client_id,scope,audience,expires_at,revoked "
                         "FROM MCPOAuthAccess WHERE token_hash=?",(_hash(token),)).fetchone()
        if not row or row["revoked"] or row["expires_at"]<=int(time.time()) or row["audience"]!=resource():
            return None
        granted=set(row["scope"].split())
        if READ not in granted:
            return None
        return {"id":row["token_hash"],"scope":"operate" if OPERATE in granted else "read",
                "client_id":row["client_id"],"expires_at":row["expires_at"],
                "auth_type":"oauth"}


def install(core) -> None:
    global _core
    _core=core
    setup()
