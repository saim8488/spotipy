"""One-off migration: copy the local SQLite history into the hosted database.

The local dashboard stores denormalised ``streams`` rows; the hosted schema
normalises tracks, so this script reuses the repository upsert path instead of
copying tables. Running it twice is safe: duplicates are ignored and API rows
are upgraded with real export durations.

Usage:
    python -m hosted.migrate --spotify-user-id <your-spotify-id>
    python -m hosted.migrate --source spotify_history.db --database-url ... --dry-run
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path
from typing import Iterator

from dotenv import load_dotenv
from sqlalchemy import func, select

from .db import init_db, make_engine, make_session_factory, session_scope
from .models import Track
from .repository import (
    finish_import,
    get_or_create_user,
    start_import,
    upsert_streams,
)
from spotify_history.config import DB_PATH

LOCAL_QUERY = """
SELECT played_at, track_uri, track_name, artist_name, album_name, ms_played, source
FROM streams
ORDER BY played_at
"""


class MigrationError(RuntimeError):
    """A migration that cannot start, with a message safe to show the user."""


def count_local_streams(source: Path | str) -> int:
    path = Path(source).expanduser()
    if not path.is_file():
        raise MigrationError(f"Local database not found: {path}")
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise MigrationError(f"Could not open {path}: {exc}") from exc
    try:
        return int(conn.execute("SELECT COUNT(*) FROM streams").fetchone()[0])
    except sqlite3.Error as exc:
        raise MigrationError(
            f"{path} does not look like a spotipy database (no streams table)."
        ) from exc
    finally:
        conn.close()


def iter_local_streams(
    source: Path | str, *, batch_size: int = 5_000
) -> Iterator[list[tuple[object, ...]]]:
    path = Path(source).expanduser()
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        cursor = conn.execute(LOCAL_QUERY)
        while True:
            batch = cursor.fetchmany(batch_size)
            if not batch:
                break
            yield [tuple(row) for row in batch]
    finally:
        conn.close()


def migrate_database(
    source: Path | str,
    database_url: str,
    spotify_user_id: str,
    *,
    display_name: str | None = None,
    dry_run: bool = False,
    batch_size: int = 5_000,
) -> dict[str, object]:
    """Copy every local stream to one hosted user and return a summary."""
    spotify_user_id = (spotify_user_id or "").strip()
    if not spotify_user_id:
        raise MigrationError("--spotify-user-id is required.")
    total = count_local_streams(source)
    if dry_run:
        return {
            "spotify_user_id": spotify_user_id,
            "rows_found": total,
            "rows_prepared": 0,
            "rows_written": 0,
            "tracks_created": 0,
            "duplicates": 0,
            "status": "dry-run",
        }

    engine = make_engine(database_url)
    try:
        init_db(engine)
        factory = make_session_factory(engine)
        with session_scope(factory) as session:
            user = get_or_create_user(
                session, spotify_user_id, display_name=display_name
            )
            job = start_import(session, user.id, f"sqlite:{Path(source).name}")
            prepared = 0
            written = 0
            tracks = 0
            for batch in iter_local_streams(source, batch_size=batch_size):
                prepared += len(batch)
                result = upsert_streams(
                    session, user.id, batch, chunk_size=batch_size
                )
                written += result["written"]
                tracks += result["tracks_created"]
            finish_import(
                session,
                job,
                status="complete",
                rows_read=total,
                rows_prepared=prepared,
                rows_written=written,
                duplicates=max(prepared - written, 0),
            )
            user_id = user.id
            total_tracks = session.scalar(
                select(func.count()).select_from(Track)
            ) or 0
        return {
            "spotify_user_id": spotify_user_id,
            "user_id": user_id,
            "rows_found": total,
            "rows_prepared": prepared,
            "rows_written": written,
            "tracks_created": tracks,
            "tracks_total": total_tracks,
            "duplicates": max(prepared - written, 0),
            "status": "complete",
        }
    finally:
        engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source",
        default=str(DB_PATH),
        help=f"local SQLite database (default: {DB_PATH})",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="hosted Postgres URL (default: $DATABASE_URL)",
    )
    parser.add_argument(
        "--env-file",
        default=".env.hosted" if Path(".env.hosted").exists() else None,
        help="read DATABASE_URL from this file (default: .env.hosted if present)",
    )
    parser.add_argument(
        "--spotify-user-id",
        required=True,
        help="the Spotify id this history belongs to (from the hosted app)",
    )
    parser.add_argument("--display-name", default=None)
    parser.add_argument(
        "--batch-size", type=int, default=5_000, help="rows fetched/written per batch"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="count rows without touching the host"
    )
    args = parser.parse_args(argv)

    if args.env_file:
        load_dotenv(args.env_file, override=False)
    database_url = args.database_url or os.getenv("DATABASE_URL", "")
    if not args.dry_run and not database_url:
        print(
            "Set DATABASE_URL, pass --database-url, or use --env-file "
            "(Supabase connection string).",
            file=sys.stderr,
        )
        return 2
    if args.batch_size < 1:
        print("--batch-size must be positive.", file=sys.stderr)
        return 2

    try:
        summary = migrate_database(
            args.source,
            database_url,
            args.spotify_user_id,
            display_name=args.display_name,
            dry_run=args.dry_run,
            batch_size=args.batch_size,
        )
    except MigrationError as exc:
        print(f"Migration failed: {exc}", file=sys.stderr)
        return 1

    print("Local history migration")
    for key in (
        "spotify_user_id",
        "rows_found",
        "rows_prepared",
        "rows_written",
        "tracks_created",
        "duplicates",
        "status",
    ):
        print(f"  {key.replace('_', ' ').title():<18} {summary.get(key)}")
    if args.dry_run:
        print("  Dry run: nothing was written.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
