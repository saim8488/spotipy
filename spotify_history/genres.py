"""Genre cache helpers: Spotify results plus optional local overrides."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable

from .config import DB_PATH
from .db import load_artist_genres

DEFAULT_OVERRIDE_PATH = Path("data/artist_genres.json")


def _clean_genres(value: object) -> list[str]:
    """Normalize a JSON value into a de-duplicated list of genre names."""
    if isinstance(value, str):
        items: Iterable[object] = [value]
    elif isinstance(value, list):
        items = value
    else:
        return []
    return sorted({str(item).strip() for item in items if str(item).strip()})


def load_genre_overrides(path: Path | str = DEFAULT_OVERRIDE_PATH) -> dict[str, list[str]]:
    """Read optional manual genres from a JSON object of artist → genres.

    The file is intentionally outside version control (`data/` is gitignored) so
    you can seed genres before Spotify's API limit lifts.
    """
    override_path = Path(path).expanduser()
    if not override_path.exists():
        return {}
    try:
        payload = json.loads(override_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return {
        str(artist).strip(): genres
        for artist, genres in payload.items()
        if str(artist).strip() and _clean_genres(genres)
    }


def load_all_genres(
    db_path: Path | str = DB_PATH,
    override_path: Path | str = DEFAULT_OVERRIDE_PATH,
) -> dict[str, list[str]]:
    """Return a case-insensitive artist → genres map for analytics.

    Manually overridden genres are used first; Spotify results then win when
    they are available. Empty Spotify results never erase a useful override.
    """
    result: dict[str, list[str]] = {}
    for artist, genres in load_genre_overrides(override_path).items():
        result[artist.casefold()] = _clean_genres(genres)
    for artist, genres in load_artist_genres(db_path).items():
        cleaned = _clean_genres(genres)
        if cleaned:
            result[artist.casefold()] = cleaned
    return result
