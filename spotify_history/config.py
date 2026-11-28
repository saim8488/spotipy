"""Paths, credentials and constants shared by every script."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "spotify_history.db"
ENV_PATH = ROOT / ".env"
CACHE_PATH = ROOT / ".cache"
DATA_DIR = ROOT / "data"
TOPS_DIR = DATA_DIR / "tops"

# Spotify rejects "localhost"; use an explicit IPv4 loopback address and port.
DEFAULT_REDIRECT_URI = "http://127.0.0.1:8888/callback"
SCOPES = ("user-read-recently-played", "user-top-read")


class ConfigError(RuntimeError):
    """Raised when credentials or a cached token are missing/invalid."""


def configure_console() -> None:
    """Use UTF-8 on Windows consoles so track/artist names never break printing."""
    import sys

    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def load_env() -> None:
    """Load the project .env without overriding values already in the environment."""
    load_dotenv(ENV_PATH, override=False)


def credentials() -> tuple[str, str, str]:
    """Return (client_id, client_secret, redirect_uri) or raise ConfigError."""
    load_env()
    client_id = os.getenv("SPOTIPY_CLIENT_ID", "").strip()
    client_secret = os.getenv("SPOTIPY_CLIENT_SECRET", "").strip()
    redirect_uri = os.getenv("SPOTIPY_REDIRECT_URI", "").strip() or DEFAULT_REDIRECT_URI

    placeholders = ("your_client_id_here", "your_client_secret_here")
    problems: list[str] = []
    if not client_id or client_id in placeholders:
        problems.append("SPOTIPY_CLIENT_ID")
    if not client_secret or client_secret in placeholders:
        problems.append("SPOTIPY_CLIENT_SECRET")
    if problems:
        raise ConfigError(
            f"Missing {', '.join(problems)} in {ENV_PATH}. "
            "Run `python setup_auth.py` first (it can create .env for you)."
        )
    if "localhost" in redirect_uri.lower() or redirect_uri.rstrip("/") == "http://127.0.0":
        raise ConfigError(
            "Spotify no longer accepts 'localhost' or incomplete loopback URIs. "
            f"Set SPOTIPY_REDIRECT_URI={DEFAULT_REDIRECT_URI} in both .env and the "
            "Spotify Developer Dashboard (exact match)."
        )
    return client_id, client_secret, redirect_uri


def cache_path() -> Path:
    """Location of the token cache (overridable with SPOTIPY_CACHE_PATH)."""
    load_env()
    return Path(os.getenv("SPOTIPY_CACHE_PATH", str(CACHE_PATH))).expanduser()
