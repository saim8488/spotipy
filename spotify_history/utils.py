"""Small, dependency-light helpers shared by the command-line scripts."""

from __future__ import annotations

import hashlib
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Iterator, TypeVar

import requests
from spotipy.exceptions import SpotifyException

ISO_UTC = "%Y-%m-%dT%H:%M:%SZ"
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
T = TypeVar("T")


def normalize_utc_timestamp(value: Any) -> str | None:
    """Convert any accepted timestamp to second-precision ISO-8601 UTC ('...Z').

    Second precision is deliberate: it makes API and extended-history rows
    comparable (and deduplicable) even when one source includes milliseconds.
    Naive timestamps are assumed to already be UTC.
    """
    if value is None:
        return None

    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed: datetime | None = datetime.fromisoformat(text)
        except ValueError:
            parsed = None
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
                try:
                    parsed = datetime.strptime(text, fmt)
                    break
                except ValueError:
                    continue
            if parsed is None:
                return None
    elif isinstance(value, datetime):
        parsed = value
    elif hasattr(value, "to_pydatetime"):  # pandas.Timestamp
        try:
            parsed = value.to_pydatetime()
        except Exception:
            return None
    else:
        return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime(ISO_UTC)


def clean_text(value: Any) -> str | None:
    """Return a stripped string, or None for missing/blank values."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def primary_artist(track: dict[str, Any]) -> str | None:
    """First artist name from a Spotify track object."""
    artists = track.get("artists") or []
    if not artists:
        return None
    return clean_text(artists[0].get("name") if isinstance(artists[0], dict) else artists[0])


def synthetic_uri(played_at: str, track_name: str | None, artist_name: str | None) -> str:
    """Stable stand-in key for history rows with no Spotify track URI."""
    raw = f"{played_at}|{track_name or ''}|{artist_name or ''}"
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
    return f"spotify:unknown:{digest}"


def chunks(items: list[T], size: int = 5000) -> Iterator[list[T]]:
    """Split a list into database-sized batches."""
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _retry_after_seconds(exc: SpotifyException) -> float | None:
    headers = getattr(exc, "headers", None) or {}
    header = headers.get("Retry-After") or headers.get("retry-after")
    if header is None:
        return None
    try:
        return max(0.0, float(header))
    except (TypeError, ValueError):
        try:
            when = parsedate_to_datetime(str(header))
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError):
            return None


def retry_call(
    label: str,
    func: Callable[..., T],
    *args: Any,
    max_retries: int = 5,
    base_delay: float = 2.0,
    **kwargs: Any,
) -> T:
    """Call a Spotify endpoint, backing off on 429/5xx and connection blips."""
    for attempt in range(1, max_retries + 1):
        try:
            return func(*args, **kwargs)
        except SpotifyException as exc:
            status = getattr(exc, "http_status", None)
            if status not in RETRYABLE_STATUS or attempt == max_retries:
                raise
            delay = _retry_after_seconds(exc) or min(base_delay * 2 ** (attempt - 1), 60.0)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            if attempt == max_retries:
                raise
            delay = min(base_delay * 2 ** (attempt - 1), 60.0)

        print(f"[retry] {label}: attempt {attempt}/{max_retries} failed; waiting {delay:.0f}s")
        time.sleep(delay)

    raise AssertionError("unreachable")  # pragma: no cover
