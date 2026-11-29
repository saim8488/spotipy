"""SQLite storage: one deduplicated `streams` table for every data source."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .config import DB_PATH
from .utils import ISO_UTC, clean_text, normalize_utc_timestamp

COLUMNS = (
    "played_at",
    "track_uri",
    "track_name",
    "artist_name",
    "album_name",
    "ms_played",
    "source",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS streams (
    played_at    TEXT NOT NULL,
    track_uri    TEXT NOT NULL,
    track_name   TEXT,
    artist_name  TEXT,
    album_name   TEXT,
    ms_played    INTEGER NOT NULL,
    source       TEXT NOT NULL CHECK (source IN ('api', 'extended_history')),
    PRIMARY KEY (played_at, track_uri)
);
CREATE INDEX IF NOT EXISTS idx_streams_artist ON streams(artist_name);
CREATE INDEX IF NOT EXISTS idx_streams_album  ON streams(album_name);
CREATE TABLE IF NOT EXISTS media (
    kind       TEXT NOT NULL CHECK (kind IN ('track', 'artist', 'album')),
    entity_key TEXT NOT NULL,
    image_url  TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (kind, entity_key)
);
CREATE TABLE IF NOT EXISTS artist_genres (
    artist_name TEXT PRIMARY KEY,
    genres      TEXT NOT NULL,
    source      TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
"""

INSERT_SQL = (
    "INSERT OR IGNORE INTO streams "
    "(played_at, track_uri, track_name, artist_name, album_name, ms_played, source) "
    "VALUES (?, ?, ?, ?, ?, ?, ?)"
)

# Optional importer mode: keep the composite key but replace an API row's
# duration with the real play duration from the extended history file.
UPSERT_PREFER_EXTENDED_SQL = """
INSERT INTO streams
    (played_at, track_uri, track_name, artist_name, album_name, ms_played, source)
VALUES (?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(played_at, track_uri) DO UPDATE SET
    track_name  = excluded.track_name,
    artist_name = excluded.artist_name,
    album_name  = excluded.album_name,
    ms_played   = excluded.ms_played,
    source      = 'extended_history'
WHERE streams.source = 'api'
"""


def connect(db_path: Path | str = DB_PATH, *, readonly: bool = False) -> sqlite3.Connection:
    """Open a connection; read-only mode never creates a database file."""
    path = Path(db_path).expanduser()
    if readonly:
        uri = f"{path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=10)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=10000")
    conn.row_factory = sqlite3.Row
    return conn


def init_db(db_path: Path | str = DB_PATH) -> None:
    """Create the schema if it does not exist yet."""
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def db_fingerprint(db_path: Path | str = DB_PATH) -> tuple[tuple[int, int], ...]:
    """Size + mtime of the DB and WAL files; a change busts dashboard caches."""
    path = Path(db_path).expanduser()
    fingerprint: list[tuple[int, int]] = []
    for candidate in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
        if candidate.exists():
            stat = candidate.stat()
            fingerprint.append((stat.st_size, stat.st_mtime_ns))
    return tuple(fingerprint) or ((0, 0),)


def make_stream(
    played_at: Any,
    track_uri: Any,
    track_name: Any,
    artist_name: Any,
    album_name: Any,
    ms_played: Any,
    source: str,
) -> tuple[str, str, str | None, str | None, str | None, int, str] | None:
    """Normalize one play into a row tuple; return None if it is unusable."""
    timestamp = normalize_utc_timestamp(played_at)
    uri = clean_text(track_uri)
    if not timestamp or not uri:
        return None
    try:
        duration = max(0, int(float(ms_played or 0)))
    except (TypeError, ValueError):
        duration = 0
    return (
        timestamp,
        uri,
        clean_text(track_name),
        clean_text(artist_name),
        clean_text(album_name),
        duration,
        source,
    )


def insert_streams(
    rows: Iterable[tuple[Any, ...] | None],
    *,
    db_path: Path | str = DB_PATH,
    prefer_extended: bool = False,
) -> int:
    """Bulk-insert rows and return the number of inserted/replaced rows."""
    valid = [row for row in rows if row]
    if not valid:
        init_db(db_path)
        return 0

    init_db(db_path)
    sql = UPSERT_PREFER_EXTENDED_SQL if prefer_extended else INSERT_SQL
    conn = connect(db_path)
    try:
        before = conn.total_changes
        conn.executemany(sql, valid)
        conn.commit()
        return conn.total_changes - before
    finally:
        conn.close()


MEDIA_SQL = (
    "INSERT OR REPLACE INTO media (kind, entity_key, image_url, updated_at) "
    "VALUES (?, ?, ?, ?)"
)


def upsert_media(
    rows: Iterable[tuple[str, str, str | None]],
    *,
    db_path: Path | str = DB_PATH,
) -> int:
    """Cache image URLs by (kind, entity_key); returns rows written."""
    now = datetime.now(timezone.utc).strftime(ISO_UTC)
    valid = [
        (kind, key, url, now)
        for kind, key, url in rows
        if kind and key and url
    ]
    if not valid:
        return 0
    init_db(db_path)
    conn = connect(db_path)
    try:
        before = conn.total_changes
        conn.executemany(MEDIA_SQL, valid)
        conn.commit()
        return conn.total_changes - before
    finally:
        conn.close()


def load_media(db_path: Path | str = DB_PATH) -> dict[tuple[str, str], str]:
    """Return {(kind, entity_key): image_url} for all cached artwork."""
    path = Path(db_path).expanduser()
    if not path.exists():
        return {}
    try:
        conn = connect(path, readonly=True)
    except sqlite3.OperationalError:
        return {}
    try:
        rows = conn.execute(
            "SELECT kind, entity_key, image_url FROM media WHERE image_url IS NOT NULL"
        ).fetchall()
        return {(row["kind"], row["entity_key"]): row["image_url"] for row in rows}
    finally:
        conn.close()


GENRES_SQL = (
    "INSERT OR REPLACE INTO artist_genres "
    "(artist_name, genres, source, updated_at) VALUES (?, ?, ?, ?)"
)


def upsert_artist_genres(
    rows: Iterable[tuple[str, Iterable[str]]],
    *,
    db_path: Path | str = DB_PATH,
    source: str = "spotify",
) -> int:
    """Cache one genre list per artist; returns rows written."""
    now = datetime.now(timezone.utc).strftime(ISO_UTC)
    valid: list[tuple[str, str, str, str]] = []
    for artist, genres in rows:
        name = clean_text(artist)
        if not name:
            continue
        cleaned = sorted({clean_text(genre) for genre in genres if clean_text(genre)})
        valid.append((name, json.dumps(cleaned), source, now))
    if not valid:
        return 0
    init_db(db_path)
    conn = connect(db_path)
    try:
        before = conn.total_changes
        conn.executemany(GENRES_SQL, valid)
        conn.commit()
        return conn.total_changes - before
    finally:
        conn.close()


def load_artist_genres(db_path: Path | str = DB_PATH) -> dict[str, list[str]]:
    """Return cached Spotify genres by exact artist name."""
    path = Path(db_path).expanduser()
    if not path.exists():
        return {}
    try:
        conn = connect(path, readonly=True)
    except sqlite3.OperationalError:
        return {}
    try:
        rows = conn.execute("SELECT artist_name, genres FROM artist_genres").fetchall()
    except sqlite3.OperationalError:  # older DBs without the genres table
        return {}
    finally:
        conn.close()
    result: dict[str, list[str]] = {}
    for row in rows:
        try:
            genres = json.loads(row["genres"])
        except (TypeError, ValueError):
            continue
        if isinstance(genres, list):
            result[row["artist_name"]] = [str(genre) for genre in genres]
    return result


def count_streams(db_path: Path | str = DB_PATH) -> int:
    """Total row count, or 0 when the database has not been created yet."""
    path = Path(db_path).expanduser()
    if not path.exists():
        return 0
    try:
        conn = connect(path, readonly=True)
    except sqlite3.OperationalError:
        return 0
    try:
        return int(conn.execute("SELECT COUNT(*) FROM streams").fetchone()[0])
    finally:
        conn.close()
