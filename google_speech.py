"""Google Chirp 3 HD: bounded native REST and persistent conservative spend guard."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import sqlite3
import time

from pathlib import Path

from fastapi import HTTPException

import speech_config as config

MONTH_LIMIT = 900_000
WINDOW_SECONDS = 32 * 86400
URL = "https://texttospeech.googleapis.com/v1/text:synthesize"
SCOPE = "https://www.googleapis.com/auth/cloud-platform"
MAX_TEXT_BYTES = 5000
TOKEN_CACHE = {}
TOKEN_LOCK = asyncio.Lock()


def init_ledger(path):
    with sqlite3.connect(str(path)) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS GoogleSpeechReservations (
            id INTEGER PRIMARY KEY, project TEXT NOT NULL, provider TEXT NOT NULL,
            reserved_at INTEGER NOT NULL, units INTEGER NOT NULL CHECK(units > 0))""")
        db.execute("CREATE INDEX IF NOT EXISTS GoogleSpeechReservations_time ON GoogleSpeechReservations(reserved_at)")


def reserve(path, project, provider, units, now=None):
    """Commit before the upstream request; no refund on uncertain/billable failures.

    Rolling 32 days and proxy-wide cap cover any calendar month/time zone, even
    when providers are renamed. Only count bytes, never log lesson text.
    """
    now = int(time.time()) if now is None else int(now)
    if type(units) is not int or units <= 0 or units > MAX_TEXT_BYTES:
        raise ValueError("Invalid speech reservation")
    try:
        # mode=rw refuses a missing DB instead of recreating and resetting usage.
        db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=rw", uri=True, timeout=5)
        try:
            db.execute("BEGIN IMMEDIATE")
            total = db.execute("SELECT COALESCE(SUM(units),0) FROM GoogleSpeechReservations WHERE reserved_at > ?",
                               (now - WINDOW_SECONDS,)).fetchone()[0]
            if total + units > MONTH_LIMIT:
                raise HTTPException(429, "Google Speech free-usage guard reached; use local speech")
            db.execute("INSERT INTO GoogleSpeechReservations(project,provider,reserved_at,units) VALUES (?,?,?,?)",
                       (project, provider, now, units))
            db.commit()
        finally:
            db.close()
    except sqlite3.Error:
        raise HTTPException(503, "Google Speech usage ledger unavailable; use local speech") from None


def usage(path):
    try:
        with sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True) as db:
            total = db.execute("SELECT COALESCE(SUM(units),0) FROM GoogleSpeechReservations WHERE reserved_at > ?",
                               (int(time.time()) - WINDOW_SECONDS,)).fetchone()[0]
        return total
    except sqlite3.Error:
        return None


def _jwt_assertion(info):
    # google-auth performs RSA signing; construct only the explicitly allowed
    # service-account grant for Google's official fixed token endpoint.
    from google.auth import crypt, jwt
    signer = crypt.RSASigner.from_string(info["private_key"])
    now = int(time.time())
    return jwt.encode(signer, {"iss": info["client_email"], "scope": SCOPE,
                              "aud": "https://oauth2.googleapis.com/token", "iat": now, "exp": now + 3600}).decode("ascii")


async def access_token(client, info):
    fingerprint = hashlib.sha256((info["client_email"] + "\n" + info["private_key"]).encode()).hexdigest()
    async with TOKEN_LOCK:
        cached = TOKEN_CACHE.get(fingerprint)
        if cached and cached[1] > time.monotonic() + 60:
            return cached[0]
        assertion = _jwt_assertion(info)
        # Bounded response; token exchange is not speech synthesis.
        async with asyncio.timeout(15), client.stream("POST", "https://oauth2.googleapis.com/token",
                data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion},
                timeout=15, follow_redirects=False) as response:
            if response.status_code != 200:
                raise HTTPException(503, "Google Speech authentication unavailable")
            raw = bytearray()
            async for chunk in response.aiter_bytes():
                if len(raw) + len(chunk) > 32768:
                    raise HTTPException(503, "Google Speech authentication unavailable")
                raw.extend(chunk)
        try:
            data = json.loads(raw)
            token, expires = data["access_token"], int(data["expires_in"])
            if not isinstance(token, str) or not token or len(token) > 8192 or any(c.isspace() for c in token) or expires <= 0:
                raise ValueError
        except (ValueError, TypeError, KeyError):
            raise HTTPException(503, "Google Speech authentication unavailable") from None
        TOKEN_CACHE.clear()  # only one configured Google model; no old keys cached
        TOKEN_CACHE[fingerprint] = (token, time.monotonic() + min(expires, 3600))
        return token


def request_payload(data):
    text = data["input"]
    units = len(text.encode("utf-8"))
    if units > MAX_TEXT_BYTES:
        raise HTTPException(413, "Google Speech input exceeds 5000 bytes")
    voice = data["voice"]
    return units, {"input": {"text": text}, "voice": {"languageCode": voice[:5], "name": voice},
                   "audioConfig": {"audioEncoding": "MP3", "speakingRate": data.get("speed", 1)}}


def decode_response(body, max_bytes):
    try:
        data = json.loads(body)
        encoded = data["audioContent"]
        if not isinstance(encoded, str):
            raise ValueError
        if len(encoded) > ((max_bytes + 2) // 3) * 4:
            raise ValueError
        audio = base64.b64decode(encoded, validate=True)
        if len(audio) > max_bytes:
            raise ValueError
        return audio
    except (ValueError, TypeError, KeyError, RecursionError):
        raise HTTPException(502, "Google Speech returned invalid audio") from None
