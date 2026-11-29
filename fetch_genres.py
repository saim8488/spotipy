"""Cache Spotify artist genres for local genre analytics.

Spotify does not include genres in listening history, so this script resolves
artist names once and stores the genre lists in the local `artist_genres`
table. The dashboard reads that cache; it never calls Spotify itself.

Usage:
    python fetch_genres.py --dry-run
    python fetch_genres.py --max-artists 100
    python fetch_genres.py --refresh        # re-check artists already cached
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from spotify_history.config import DB_PATH
from spotify_history.db import (
    connect,
    load_artist_genres,
    upsert_artist_genres,
)
from spotify_history.spotify_api import api_call, get_client
from spotify_history.utils import SpotifyRateLimit


def missing_artists(db_path: Path, *, refresh: bool = False) -> list[str]:
    """Return artist names not yet cached (or all artists with --refresh)."""
    conn = connect(db_path, readonly=True)
    try:
        rows = conn.execute(
            "SELECT DISTINCT artist_name FROM streams "
            "WHERE artist_name IS NOT NULL ORDER BY artist_name"
        ).fetchall()
    finally:
        conn.close()

    cached = {name.casefold() for name in load_artist_genres(db_path)}
    result: list[str] = []
    seen: set[str] = set()
    for row in rows:
        name = str(row["artist_name"]).strip()
        key = name.casefold()
        if not name or key in seen:
            continue
        seen.add(key)
        if refresh or key not in cached:
            result.append(name)
    return result


def artist_genres(sp, name: str) -> list[str]:
    """Resolve one artist name to Spotify's genre list, best effort."""
    result = api_call(f"artist search '{name}'", sp.search, q=name, type="artist", limit=5)
    items = (result.get("artists") or {}).get("items") or []
    if not items:
        return []
    match = next(
        (item for item in items if str(item.get("name", "")).casefold() == name.casefold()),
        items[0],
    )
    genres = match.get("genres")
    if not isinstance(genres, list) or not genres:
        full = api_call(f"artist details '{name}'", sp.artist, match["id"])
        genres = full.get("genres") or []
    return [str(genre).strip() for genre in genres if str(genre).strip()]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=str(DB_PATH), help="path to the SQLite database")
    parser.add_argument("--max-artists", type=int, default=200, help="max artists per run")
    parser.add_argument("--refresh", action="store_true", help="re-check cached artists too")
    parser.add_argument("--dry-run", action="store_true", help="show counts, make no changes")
    args = parser.parse_args()

    db_path = Path(args.db).expanduser()
    if not db_path.exists():
        print(f"Database not found: {db_path}", file=sys.stderr)
        return 1

    try:
        wanted = missing_artists(db_path, refresh=args.refresh)
        batch = wanted[: max(0, args.max_artists)]
        cached = load_artist_genres(db_path)
        print(f"Artists with cached genres: {len(cached):,}")
        print(f"Artists to resolve: {len(wanted):,}")
        print(f"This run: {len(batch):,}")
        if args.dry_run or not batch:
            return 0

        sp = get_client()
        rows: list[tuple[str, list[str]]] = []
        for number, name in enumerate(batch, start=1):
            try:
                genres = artist_genres(sp, name)
            except SpotifyRateLimit:
                raise
            except Exception as exc:
                print(f"  skipped {name}: {exc}")
                continue
            rows.append((name, genres))
            if number % 20 == 0 or number == len(batch):
                print(f"  resolved: {number}/{len(batch)}")

        written = upsert_artist_genres(rows, db_path=db_path, source="spotify")
        remaining = missing_artists(db_path)
        print(f"Genre rows cached: {written:,}")
        print(f"Still missing: {len(remaining):,}")
        if remaining:
            print("Run this script again to continue (limits are per run).")
        return 0
    except Exception as exc:  # includes friendly rate-limit and auth errors
        print(f"fetch_genres failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
