"""Pull the last 50 plays from Spotify for one hosted user.

Spotify only exposes a rolling 50-item window and the free Render service has
no background worker, so the web app calls this on page load, throttled by
``SpotifyAccount.last_synced_at``. Imported Extended Streaming History remains
the source of truth; API rows only fill the gap since the last export.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import requests
from sqlalchemy.orm import Session

from poll_recent import extract_row

from .crypto import TokenCipher, TokenDecryptionError
from .models import SpotifyAccount
from .oauth import HTTPClient, OAuthError, Tokens, refresh_tokens
from .repository import load_refresh_token, save_refresh_token, upsert_streams
from .settings import Settings

RECENTLY_PLAYED_URL = "https://api.spotify.com/v1/me/player/recently-played"
DEFAULT_MIN_INTERVAL_SECONDS = 10 * 60
MAX_RECENT_ITEMS = 50


class SyncError(RuntimeError):
    """A Spotify API failure that is safe to show in the UI."""


@dataclass(frozen=True)
class SyncResult:
    status: str  # synced | skipped | reconnect | failed
    rows_fetched: int = 0
    rows_written: int = 0
    duplicates: int = 0
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.status in {"synced", "skipped"}


def _as_utc(value: datetime) -> datetime:
    """SQLite hands back naive datetimes even for timezone-aware columns."""
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _seconds_since(value: datetime | None, now: float) -> float | None:
    if value is None:
        return None
    return now - _as_utc(value).timestamp()


def _api_error(response: Any) -> SyncError:
    status = getattr(response, "status_code", "unknown")
    retry_after = None
    headers = getattr(response, "headers", None)
    if headers:
        retry_after = headers.get("Retry-After")
    message = f"Spotify API request failed (HTTP {status})."
    if retry_after:
        message += f" Retry after {retry_after} seconds."
    return SyncError(message)


def fetch_recently_played(
    access_token: str,
    *,
    http: HTTPClient = requests,
    limit: int = MAX_RECENT_ITEMS,
) -> list[dict[str, Any]]:
    """Return recent-play items; raise :class:`SyncError` on failure."""
    if not access_token:
        raise ValueError("Access token is required.")
    safe_limit = min(max(int(limit), 1), MAX_RECENT_ITEMS)
    response = http.get(
        RECENTLY_PLAYED_URL,
        headers={"Authorization": f"Bearer {access_token}"},
        params={"limit": safe_limit},
        timeout=15,
    )
    if getattr(response, "status_code", 0) != 200:
        raise _api_error(response)
    try:
        payload = response.json()
    except Exception as exc:  # noqa: BLE001
        raise SyncError("Spotify returned invalid JSON for recent plays.") from exc
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise SyncError("Spotify returned an unexpected recent-plays response.")
    return [item for item in items if isinstance(item, dict)]


def sync_recent_plays(
    session: Session,
    user_id: int,
    settings: Settings,
    cipher: TokenCipher,
    *,
    http_post: HTTPClient = requests,
    http_get: HTTPClient = requests,
    now: float | None = None,
    min_interval_seconds: int = DEFAULT_MIN_INTERVAL_SECONDS,
    force: bool = False,
) -> SyncResult:
    """Refresh the token if needed and upsert the latest 50 plays.

    This never raises for network/OAuth problems; the caller gets a status it
    can show. The caller owns the transaction.
    """
    current = time.time() if now is None else now
    account = session.get(SpotifyAccount, user_id)
    try:
        refresh_token = load_refresh_token(session, user_id, cipher)
    except TokenDecryptionError:
        return SyncResult(
            status="reconnect",
            error="The stored Spotify token could not be read. Link Spotify again.",
        )
    if not refresh_token:
        return SyncResult(status="reconnect", error="Spotify is not linked.")

    elapsed = _seconds_since(account.last_synced_at if account else None, current)
    if not force and elapsed is not None and elapsed < min_interval_seconds:
        return SyncResult(status="skipped")

    try:
        tokens: Tokens = refresh_tokens(
            settings, refresh_token=refresh_token, http=http_post, now=current
        )
    except OAuthError as exc:
        return SyncResult(status="failed", error=str(exc))

    try:
        items = fetch_recently_played(tokens.access_token, http=http_get)
    except SyncError as exc:
        return SyncResult(status="failed", error=str(exc))

    rows = [row for row in (extract_row(item) for item in items) if row]
    result = upsert_streams(session, user_id, rows)
    written = int(result["written"])
    prepared = int(result["prepared"])

    if account is None:
        account = SpotifyAccount(user_id=user_id)
        session.add(account)
    # Spotify sometimes keeps the same refresh token; only replace it when a
    # new one is actually issued.
    if tokens.refresh_token and tokens.refresh_token != refresh_token:
        save_refresh_token(
            session,
            user_id,
            cipher,
            tokens.refresh_token,
            scopes=tokens.scope,
            token_type=tokens.token_type,
        )
    account.last_synced_at = datetime.fromtimestamp(current, timezone.utc)
    session.flush()

    return SyncResult(
        status="synced",
        rows_fetched=len(items),
        rows_written=written,
        duplicates=max(prepared - written, 0),
    )
