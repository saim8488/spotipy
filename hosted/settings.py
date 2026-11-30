"""Environment-driven settings for the hosted app.

Secrets are read from the environment and never logged. Importing this module
does not read the environment; call :meth:`Settings.from_env` explicitly so
tests and local scripts stay predictable.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping


class SettingsError(RuntimeError):
    """Raised when required configuration is missing or obviously unsafe."""


REQUIRED_VARIABLES = (
    "DATABASE_URL",
    "SPOTIFY_CLIENT_ID",
    "SPOTIFY_CLIENT_SECRET",
    "SPOTIFY_REDIRECT_URI",
    "TOKEN_ENCRYPTION_KEY",
    "SESSION_SECRET",
)

MIN_SESSION_SECRET_LENGTH = 32


def _clean(value: object) -> str:
    return str(value).strip() if value is not None else ""


def _is_loopback(url: str) -> bool:
    return url.startswith(("http://127.0.0.1", "http://localhost"))


@dataclass(frozen=True)
class Settings:
    """Validated runtime configuration for the hosted app."""

    database_url: str
    spotify_client_id: str
    spotify_client_secret: str
    redirect_uri: str
    token_key: str
    session_secret: str
    cookie_secure: bool = True
    session_ttl_seconds: int = 60 * 60 * 24 * 30

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        """Build settings from environment variables, failing with a clear list."""
        source = os.environ if env is None else env
        missing = [name for name in REQUIRED_VARIABLES if not _clean(source.get(name))]
        if missing:
            raise SettingsError(
                "Missing required environment variables: "
                + ", ".join(missing)
                + ". Copy .env.hosted.example and fill it in, or set them on the host."
            )

        database_url = _clean(source["DATABASE_URL"])
        if not database_url.startswith(("postgres://", "postgresql://", "sqlite://")):
            raise SettingsError(
                "DATABASE_URL must start with postgresql:// (or sqlite:// for local tests)."
            )

        redirect_uri = _clean(source["SPOTIFY_REDIRECT_URI"])
        if not redirect_uri.startswith(("http://", "https://")):
            raise SettingsError("SPOTIFY_REDIRECT_URI must be an absolute http(s) URL.")
        if redirect_uri.startswith("http://") and not _is_loopback(redirect_uri):
            raise SettingsError(
                "SPOTIFY_REDIRECT_URI must use https outside local development. "
                "Spotify rejects insecure redirect URIs."
            )

        session_secret = _clean(source["SESSION_SECRET"])
        if len(session_secret) < MIN_SESSION_SECRET_LENGTH:
            raise SettingsError(
                f"SESSION_SECRET must be at least {MIN_SESSION_SECRET_LENGTH} characters."
            )

        ttl = _clean(source.get("SESSION_TTL_SECONDS", "")) or str(60 * 60 * 24 * 30)
        try:
            ttl_seconds = int(ttl)
        except ValueError as exc:
            raise SettingsError("SESSION_TTL_SECONDS must be an integer.") from exc
        if ttl_seconds < 60:
            raise SettingsError("SESSION_TTL_SECONDS must be at least 60.")

        secure_default = "0" if _is_loopback(redirect_uri) else "1"
        cookie_secure = _clean(
            source.get("COOKIE_SECURE", secure_default)
        ).lower() not in {"0", "false", "no"}

        return cls(
            database_url=database_url,
            spotify_client_id=_clean(source["SPOTIFY_CLIENT_ID"]),
            spotify_client_secret=_clean(source["SPOTIFY_CLIENT_SECRET"]),
            redirect_uri=redirect_uri,
            token_key=_clean(source["TOKEN_ENCRYPTION_KEY"]),
            session_secret=session_secret,
            cookie_secure=cookie_secure,
            session_ttl_seconds=ttl_seconds,
        )

    def redacted(self) -> dict[str, object]:
        """Safe-to-log view: never include secrets or the database password."""
        return {
            "database_url": _redact_database_url(self.database_url),
            "spotify_client_id": self.spotify_client_id[:4] + "…"
            if self.spotify_client_id
            else "",
            "redirect_uri": self.redirect_uri,
            "cookie_secure": self.cookie_secure,
            "session_ttl_seconds": self.session_ttl_seconds,
        }


def _redact_database_url(url: str) -> str:
    """Hide the password in a Postgres URL."""
    if "://" not in url:
        return url
    scheme, rest = url.split("://", 1)
    if "@" not in rest:
        return url
    credentials, host = rest.rsplit("@", 1)
    user = credentials.split(":", 1)[0]
    return f"{scheme}://{user}:***@{host}"
