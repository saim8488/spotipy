"""Poll the last 50 recently played tracks into the local SQLite database.

Spotify only exposes a rolling 50-item window, so run this every <=30 minutes
(see README.md for Windows/macOS/GitHub Actions schedulers).
"""

from __future__ import annotations

import argparse
import sys
from typing import Any

from spotify_history.config import DB_PATH
from spotify_history.db import insert_streams, make_stream, upsert_media
from spotify_history.spotify_api import api_call, get_client
from spotify_history.utils import artwork_from_track, primary_artist


def extract_row(item: dict[str, Any]) -> tuple | None:
    """Turn one recently-played item into a normalized streams row."""
    track = item.get("track") or {}
    if not track.get("uri") or not item.get("played_at"):
        return None
    album = track.get("album") or {}
    return make_stream(
        played_at=item.get("played_at"),
        track_uri=track.get("uri"),
        track_name=track.get("name"),
        artist_name=primary_artist(track),
        album_name=album.get("name"),
        # The API exposes the track duration, not the true time listened here.
        # Extended Streaming History has the real ms_played value.
        ms_played=track.get("duration_ms"),
        source="api",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=50, help="items to request (max 50)")
    parser.add_argument("--db", default=str(DB_PATH), help="path to the SQLite database")
    args = parser.parse_args()

    limit = min(max(args.limit, 1), 50)
    try:
        sp = get_client()
        result = api_call(
            "recently-played", sp.current_user_recently_played, limit=limit
        )
        items = result.get("items", []) or []
        rows = [row for row in (extract_row(item) for item in items) if row]
        skipped = len(items) - len(rows)

        inserted = insert_streams(rows, db_path=args.db)
        media_rows = [
            artwork
            for item in items
            for artwork in artwork_from_track(item.get("track") or {})
        ]
        artwork_written = upsert_media(media_rows, db_path=args.db)
        print(f"Fetched {len(items)} plays from the Spotify API.")
        print(f"New plays inserted: {inserted}")
        print(f"Artwork entries cached: {artwork_written}")
        print(f"Already stored (duplicates ignored): {len(rows) - inserted}")
        print(f"Skipped incomplete items: {skipped}")
        print(f"Database: {args.db}")
        return 0
    except Exception as exc:  # friendly CLI errors, including API/rate-limit errors
        print(f"poll_recent failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
