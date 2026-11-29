"""Spotipy client construction with file-cached tokens and safe retries."""

from __future__ import annotations

import spotipy
from spotipy.oauth2 import SpotifyOAuth

from .config import SCOPES, ConfigError, cache_path, credentials
from .utils import retry_call


def build_oauth(*, interactive: bool = False) -> SpotifyOAuth:
    """Create SpotifyOAuth; background jobs require an existing token cache."""
    client_id, client_secret, redirect_uri = credentials()
    path = cache_path()

    oauth = SpotifyOAuth(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=redirect_uri,
        scope=" ".join(SCOPES),
        cache_path=str(path),
        show_dialog=False,
    )
    if not interactive:
        cached = None
        handler = getattr(oauth, "cache_handler", None)
        if handler is not None:
            cached = handler.get_cached_token()
        if cached is None:
            raise ConfigError(
                f"No usable Spotify token in {path}. Run `python setup_auth.py` once "
                "on a machine with a browser; later runs refresh silently."
            )
    return oauth


def get_client(*, interactive: bool = False) -> spotipy.Spotify:
    """Return an authenticated client, refreshing an expired token if needed."""
    oauth = build_oauth(interactive=interactive)
    try:
        token = oauth.get_access_token(check_cache=True)
    except Exception as exc:
        raise ConfigError(
            f"Could not refresh the cached Spotify token ({exc}). "
            "Re-run `python setup_auth.py` to authorize again."
        ) from exc
    if not token:
        raise ConfigError("Spotify authorization failed; re-run `python setup_auth.py`.")
    # Let retry_call own the backoff: Spotipy/urllib3 otherwise sleeps for the full
    # Retry-After period, which can be many hours on a hard app-level limit.
    return spotipy.Spotify(
        auth_manager=oauth,
        requests_timeout=10,
        retries=0,
        status_retries=0,
    )


def api_call(label: str, func, *args, max_retries: int = 5, **kwargs):
    """Wrapper around retry_call so all scripts share one rate-limit policy."""
    return retry_call(label, func, *args, max_retries=max_retries, **kwargs)
