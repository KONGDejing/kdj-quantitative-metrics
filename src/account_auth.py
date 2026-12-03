"""Account authentication; identity is never trusted from a query parameter."""
from __future__ import annotations

import hashlib
import secrets
import time
from threading import RLock

from .accounts import is_enabled, verify_credential

COOKIE = "kdj_session"
SESSION_SECONDS = 12 * 3600
_sessions: dict[str, dict] = {}
_attempts: dict[str, list[float]] = {}
_lock = RLock()


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def allow_login(client: str) -> bool:
    now = time.monotonic()
    with _lock:
        for key in list(_attempts):
            _attempts[key] = [v for v in _attempts[key] if now - v < 60]
            if not _attempts[key]:
                del _attempts[key]
        if len(_attempts) >= 2000 and client not in _attempts:
            return False
        attempts = _attempts.setdefault(client, [])
        if len(attempts) >= 10:
            return False
        attempts.append(now)
    return True


def create_session(account_id: str) -> str:
    token = secrets.token_urlsafe(32)
    with _lock:
        now = time.time()
        for key in list(_sessions):
            if _sessions[key]["expires"] <= now:
                del _sessions[key]
        if len(_sessions) >= 1000:
            oldest = min(_sessions, key=lambda key: _sessions[key]["expires"])
            del _sessions[oldest]
        _sessions[_hash(token)] = {"account_id": account_id, "expires": now + SESSION_SECONDS}
    return token


def revoke_sessions(account_id: str) -> None:
    with _lock:
        for key in list(_sessions):
            if _sessions[key]["account_id"] == account_id:
                del _sessions[key]


def logout(token: str) -> None:
    with _lock:
        _sessions.pop(_hash(token), None)


def authenticate(request) -> str | None:
    # A member cookie must take precedence over an old owner browser write key.
    token = request.cookies.get(COOKIE, "")
    if token:
        with _lock:
            session = _sessions.get(_hash(token))
        if session and session["expires"] > time.time() and is_enabled(session["account_id"]):
            return session["account_id"]
        return None  # Never fall back to a different account after expiry.
    authorization = request.headers.get("Authorization", "")
    if authorization.startswith("Bearer "):
        identity, sep, credential = authorization[7:].partition(":")
        if sep and verify_credential(identity, credential):
            return identity
        return None
    legacy = request.headers.get("X-API-Key", "")
    if legacy and verify_credential("owner", legacy):
        return "owner"
    return None


def set_session_cookie(response, account_id: str, *, secure: bool) -> None:
    response.set_cookie(COOKIE, create_session(account_id), max_age=SESSION_SECONDS,
                        httponly=True, secure=secure, samesite="strict", path="/")
