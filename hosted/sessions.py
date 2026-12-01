"""Signed, expiring cookie values for login sessions and OAuth state.

The tokens are self-contained: ``v1.<base64url payload>.<base64url signature>``.
The payload is JSON and readable by the user, so it must never contain secrets —
only a user id, timestamps, and the post-login redirect path.

No third-party dependency is needed: this is HMAC-SHA256 with a constant-time
comparison, which is what ``itsdangerous`` would do for the same job.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

VERSION = "v1"
SESSION_COOKIE = "spotipy_session"
STATE_COOKIE = "spotipy_oauth_state"
VERIFIER_COOKIE = "spotipy_oauth_verifier"
STATE_TTL_SECONDS = 10 * 60
VERIFIER_TTL_SECONDS = 10 * 60


class SessionTokenError(ValueError):
    """Raised for a structurally invalid token, not for a bad signature."""


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def _secret_bytes(secret: str) -> bytes:
    if not isinstance(secret, str) or not secret:
        raise ValueError("A non-empty session secret is required.")
    return secret.encode("utf-8")


def sign(payload: dict[str, Any], secret: str) -> str:
    """Serialise and sign a JSON-serialisable payload."""
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    encoded = _b64encode(body)
    signature = hmac.new(
        _secret_bytes(secret), f"{VERSION}.{encoded}".encode("ascii"), hashlib.sha256
    ).digest()
    return f"{VERSION}.{encoded}.{_b64encode(signature)}"


def verify(token: str | None, secret: str, *, now: float | None = None) -> dict[str, Any] | None:
    """Return the payload for a valid, unexpired token, else ``None``.

    Every failure — malformed token, wrong key, expired claim — maps to ``None``
    so callers cannot accidentally treat an error string as an identity.
    """
    if not token or not secret:
        return None
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != VERSION:
        return None
    _, encoded, signature = parts
    expected = hmac.new(
        _secret_bytes(secret), f"{VERSION}.{encoded}".encode("ascii"), hashlib.sha256
    ).digest()
    try:
        supplied = _b64decode(signature)
    except (ValueError, TypeError):
        return None
    if not hmac.compare_digest(expected, supplied):
        return None
    try:
        payload = json.loads(_b64decode(encoded))
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    expires = payload.get("exp")
    if not isinstance(expires, int) or expires <= int(now if now is not None else time.time()):
        return None
    return payload


def create_session(
    user_id: int,
    secret: str,
    *,
    ttl_seconds: int,
    now: float | None = None,
) -> str:
    """Create a signed session token for one user."""
    if not isinstance(user_id, int) or user_id <= 0:
        raise ValueError("user_id must be a positive integer.")
    if ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be positive.")
    issued = int(now if now is not None else time.time())
    return sign({"uid": user_id, "exp": issued + int(ttl_seconds), "iat": issued}, secret)


def read_session(
    token: str | None, secret: str, *, now: float | None = None
) -> int | None:
    """Return the user id from a valid session token, else ``None``."""
    payload = verify(token, secret, now=now)
    if payload is None:
        return None
    user_id = payload.get("uid")
    if not isinstance(user_id, int) or user_id <= 0:
        return None
    return user_id


def safe_next_path(value: str | None) -> str:
    """Allow only local absolute paths, so ``?next=`` cannot redirect off-site."""
    if not value or not value.startswith("/"):
        return "/"
    if value.startswith("//") or "\\" in value or "\r" in value or "\n" in value:
        return "/"
    return value


def create_state(
    secret: str,
    *,
    next_path: str | None = None,
    ttl_seconds: int = STATE_TTL_SECONDS,
    now: float | None = None,
) -> str:
    """Create a signed OAuth ``state`` value with an optional return path."""
    issued = int(now if now is not None else time.time())
    payload = {
        "nonce": secrets.token_urlsafe(16),
        "next": safe_next_path(next_path),
        "exp": issued + int(ttl_seconds),
        "iat": issued,
    }
    return sign(payload, secret)


def read_state(
    token: str | None, secret: str, *, now: float | None = None
) -> dict[str, Any] | None:
    """Validate OAuth state and return its payload, or ``None``."""
    payload = verify(token, secret, now=now)
    if payload is None:
        return None
    if not isinstance(payload.get("nonce"), str) or not payload["nonce"]:
        return None
    payload["next"] = safe_next_path(payload.get("next"))
    return payload


def create_oauth_state(
    secret: str,
    *,
    code_verifier: str,
    next_path: str | None = None,
    ttl_seconds: int = STATE_TTL_SECONDS,
    now: float | None = None,
) -> str:
    """Carry the PKCE verifier inside the signed ``state`` parameter.

    That avoids a second short-lived cookie before the browser leaves for
    Spotify, which would otherwise be racy with client-side cookie components.
    """
    if not code_verifier:
        raise ValueError("A PKCE code verifier is required.")
    issued = int(now if now is not None else time.time())
    return sign(
        {
            "nonce": secrets.token_urlsafe(16),
            "verifier": code_verifier,
            "next": safe_next_path(next_path),
            "exp": issued + int(ttl_seconds),
            "iat": issued,
        },
        secret,
    )


def read_oauth_state(
    token: str | None, secret: str, *, now: float | None = None
) -> tuple[str, str] | None:
    """Return ``(code_verifier, next_path)`` for a valid state, else ``None``."""
    payload = read_state(token, secret, now=now)
    if payload is None:
        return None
    verifier = payload.get("verifier")
    if not isinstance(verifier, str) or not verifier:
        return None
    return verifier, payload["next"]
