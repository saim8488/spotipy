"""Spotify Authorization Code + PKCE helpers for the hosted app.

The flow is deliberately split into small functions so the web layer can stay
thin and tests can run without network access by passing a fake HTTP client
(with ``post`` and ``get`` methods).

PKCE is used even though this is a confidential client: it protects the code
from being replayed if it leaks out of a browser redirect.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Protocol
from urllib.parse import urlencode

import requests

from .settings import Settings

AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
PROFILE_URL = "https://api.spotify.com/v1/me"
DEFAULT_SCOPES = (
    "user-read-recently-played",
    "user-top-read",
    "user-read-private",
    "user-read-email",
)
HTTP_TIMEOUT_SECONDS = 15


class OAuthError(RuntimeError):
    """Raised when Spotify rejects a token request or profile lookup."""


class HTTPClient(Protocol):
    def post(self, url: str, **kwargs: Any) -> Any: ...

    def get(self, url: str, **kwargs: Any) -> Any: ...


@dataclass(frozen=True)
class Tokens:
    """Normalised token response; ``refresh_token`` may be absent on refresh."""

    access_token: str
    refresh_token: str | None
    expires_at: int
    token_type: str = "Bearer"
    scope: str | None = None


@dataclass(frozen=True)
class Profile:
    spotify_user_id: str
    display_name: str | None = None
    email: str | None = None
    avatar_url: str | None = None


def generate_pkce() -> tuple[str, str]:
    """Return ``(verifier, challenge)`` using the S256 method."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_authorize_url(
    settings: Settings,
    *,
    state: str,
    code_challenge: str,
    scopes: tuple[str, ...] | list[str] = DEFAULT_SCOPES,
    show_dialog: bool = False,
) -> str:
    """Build the URL to send the browser to for Spotify consent."""
    if not state:
        raise ValueError("OAuth state is required.")
    if not code_challenge:
        raise ValueError("PKCE code challenge is required.")
    query = urlencode(
        {
            "response_type": "code",
            "client_id": settings.spotify_client_id,
            "redirect_uri": settings.redirect_uri,
            "scope": " ".join(scopes),
            "state": state,
            "code_challenge_method": "S256",
            "code_challenge": code_challenge,
            "show_dialog": "true" if show_dialog else "false",
        }
    )
    return f"{AUTHORIZE_URL}?{query}"


def _now_epoch(now: float | None) -> int:
    return int(now if now is not None else datetime.now(timezone.utc).timestamp())


def _describe_failure(response: Any) -> str:
    status = getattr(response, "status_code", "unknown")
    try:
        payload = response.json()
    except Exception:  # noqa: BLE001 - any non-JSON body is just unhelpful
        payload = None
    if isinstance(payload, dict):
        description = payload.get("error_description") or payload.get("error")
        if description:
            return f"Spotify rejected the request ({status}): {description}"
    return f"Spotify rejected the request (HTTP {status})."


def _tokens_from_payload(payload: Any, *, now: float | None = None) -> Tokens:
    if not isinstance(payload, dict):
        raise OAuthError("Spotify returned an unexpected token response.")
    access_token = payload.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise OAuthError("Spotify token response did not include an access token.")
    try:
        expires_in = int(payload.get("expires_in") or 3600)
    except (TypeError, ValueError):
        expires_in = 3600
    refresh_token = payload.get("refresh_token")
    scope = payload.get("scope")
    return Tokens(
        access_token=access_token,
        refresh_token=refresh_token if isinstance(refresh_token, str) else None,
        expires_at=_now_epoch(now) + max(expires_in, 60),
        token_type=str(payload.get("token_type") or "Bearer"),
        scope=scope if isinstance(scope, str) else None,
    )


def exchange_code(
    settings: Settings,
    *,
    code: str,
    code_verifier: str,
    http: HTTPClient = requests,
    now: float | None = None,
) -> Tokens:
    """Exchange an authorization code for tokens, validating the response."""
    if not code:
        raise ValueError("Authorization code is required.")
    if not code_verifier:
        raise ValueError("PKCE code verifier is required.")
    response = http.post(
        TOKEN_URL,
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": settings.redirect_uri,
            "client_id": settings.spotify_client_id,
            "client_secret": settings.spotify_client_secret,
            "code_verifier": code_verifier,
        },
        timeout=HTTP_TIMEOUT_SECONDS,
    )
    if getattr(response, "status_code", 0) != 200:
        raise OAuthError(_describe_failure(response))
    try:
        payload = response.json()
    except Exception as exc:  # noqa: BLE001
        raise OAuthError("Spotify returned invalid JSON for the token request.") from exc
    return _tokens_from_payload(payload, now=now)


def refresh_tokens(
    settings: Settings,
    *,
    refresh_token: str,
    http: HTTPClient = requests,
    now: float | None = None,
) -> Tokens:
    """Refresh an expired access token.

    Spotify usually keeps the same refresh token, so callers must only replace
    the stored value when the response actually includes a new one.
    """
    if not refresh_token:
        raise ValueError("Refresh token is required.")
    response = http.post(
        TOKEN_URL,
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": settings.spotify_client_id,
            "client_secret": settings.spotify_client_secret,
        },
        timeout=HTTP_TIMEOUT_SECONDS,
    )
    if getattr(response, "status_code", 0) != 200:
        raise OAuthError(_describe_failure(response))
    try:
        payload = response.json()
    except Exception as exc:  # noqa: BLE001
        raise OAuthError("Spotify returned invalid JSON for the refresh request.") from exc
    return _tokens_from_payload(payload, now=now)


def fetch_profile(
    access_token: str, *, http: HTTPClient = requests
) -> Profile:
    """Read the current user's public profile fields."""
    if not access_token:
        raise ValueError("Access token is required.")
    response = http.get(
        PROFILE_URL,
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=HTTP_TIMEOUT_SECONDS,
    )
    if getattr(response, "status_code", 0) != 200:
        raise OAuthError(_describe_failure(response))
    try:
        payload = response.json()
    except Exception as exc:  # noqa: BLE001
        raise OAuthError("Spotify returned invalid JSON for the profile.") from exc
    if not isinstance(payload, dict) or not payload.get("id"):
        raise OAuthError("Spotify profile response did not include a user id.")
    images = payload.get("images")
    avatar = None
    if isinstance(images, list) and images:
        first = images[0]
        if isinstance(first, dict) and first.get("url"):
            avatar = str(first["url"])
    display_name = payload.get("display_name")
    email = payload.get("email")
    return Profile(
        spotify_user_id=str(payload["id"]),
        display_name=str(display_name) if display_name else None,
        email=str(email) if email else None,
        avatar_url=avatar,
    )
