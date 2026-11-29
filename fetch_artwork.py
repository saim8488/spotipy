"""Backfill cached cover art / artist photos for older or imported plays.

The poller and top-snapshot scripts cache artwork automatically from the data
Spotify already returns. This script fills in the gaps (e.g. Extended Streaming
History rows) with a few extra read-only API calls.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from spotify_history.config import DB_PATH
from spotify_history.db import connect, load_media, upsert_media
from spotify_history.spotify_api import api_call, get_client
from spotify_history.utils import SpotifyRateLimit, chunks, first_image


def missing_entries(db_path: Path) -> tuple[dict[str, tuple[str, str | None]], list[str]]:
    """Find track URIs and artist names that have no cached image yet."""
    conn = connect(db_path, readonly=True)
    try:
        tracks = conn.execute(
            "SELECT track_uri, track_name, album_name FROM streams "
            "WHERE track_uri IS NOT NULL AND track_name IS NOT NULL"
        ).fetchall()
        artists = conn.execute(
            "SELECT DISTINCT artist_name FROM streams WHERE artist_name IS NOT NULL"
        ).fetchall()
    finally:
        conn.close()

    media = load_media(db_path)
    wanted_tracks: dict[str, tuple[str, str | None]] = {}
    for row in tracks:
        name, album = row["track_name"], row["album_name"]
        if ("track", name) not in media and (not album or ("album", album) not in media):
            wanted_tracks[row["track_uri"]] = (name, album)

    wanted_artists: list[str] = []
    seen: set[str] = set()
    for row in artists:
        name = row["artist_name"]
        key = name.casefold()
        if key not in seen and ("artist", name) not in media:
            seen.add(key)
            wanted_artists.append(name)
    return wanted_tracks, wanted_artists


def track_id(value: str | None) -> str:
    """Accept either a Spotify URI or a bare track ID."""
    return (value or "").rsplit(":", 1)[-1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=str(DB_PATH), help="path to the SQLite database")
    parser.add_argument("--max-tracks", type=int, default=500, help="max track URIs per run")
    parser.add_argument("--max-artists", type=int, default=100, help="max artist searches per run")
    parser.add_argument("--skip-artists", action="store_true", help="only backfill covers")
    parser.add_argument("--dry-run", action="store_true", help="show counts, make no changes")
    args = parser.parse_args()

    db_path = Path(args.db).expanduser()
    try:
        wanted_tracks, wanted_artists = missing_entries(db_path)
        track_batch = list(wanted_tracks.items())[: max(0, args.max_tracks)]
        artist_batch = [] if args.skip_artists else wanted_artists[: max(0, args.max_artists)]
        print(f"Missing artwork: {len(wanted_tracks)} tracks, {len(wanted_artists)} artists")
        print(f"This run: {len(track_batch)} tracks, {len(artist_batch)} artists")
        if args.dry_run:
            return 0

        sp = get_client()
        media_rows: list[tuple[str, str, str]] = []
        lookup = {
            track_id(uri): (name, album)
            for uri, (name, album) in wanted_tracks.items()
        }
        batch_available: bool | None = None

        for batch_number, batch in enumerate(chunks(track_batch, 50), start=1):
            ids = [track_id(uri) for uri, _ in batch if track_id(uri)]
            tracks: list[dict] = []
            if batch_available is None and ids:
                try:
                    api_call("tracks batch probe", sp.tracks, ids[:1])
                    batch_available = True
                except SpotifyRateLimit:
                    raise
                except Exception:
                    batch_available = False
                    print("Batch track lookup unavailable; using single-track calls.")
            if batch_available and ids:
                result = api_call(f"tracks batch {batch_number}", sp.tracks, ids)
                tracks = result.get("tracks", []) or []
            else:
                for tid in ids:
                    try:
                        tracks.append(api_call(f"track {tid}", sp.track, tid))
                    except SpotifyRateLimit:
                        raise
                    except Exception as exc:
                        print(f"  skipped track {tid}: {exc}")

            for track in tracks:
                cover = first_image((track.get("album") or {}).get("images"))
                if not cover:
                    continue
                name, album = lookup.get(track_id(track.get("uri")), (None, None))
                if name:
                    media_rows.append(("track", name, cover))
                if album:
                    media_rows.append(("album", album, cover))
            print(f"  covers: batch {batch_number} done")

        for number, name in enumerate(artist_batch, start=1):
            result = api_call(
                f"artist search {number}/{len(artist_batch)}",
                sp.search,
                q=name,
                type="artist",
                limit=1,
            )
            found = (result.get("artists") or {}).get("items") or []
            photo = first_image(found[0].get("images")) if found else None
            if photo:
                media_rows.append(("artist", name, photo))
            if number % 20 == 0:
                print(f"  artists: {number}/{len(artist_batch)} checked")

        written = upsert_media(media_rows, db_path=db_path)
        print(f"Artwork entries cached: {written}")
        remaining_tracks, remaining_artists = missing_entries(db_path)
        print(f"Still missing: {len(remaining_tracks)} tracks, {len(remaining_artists)} artists")
        if remaining_tracks or remaining_artists:
            print("Run this script again to continue (limits are per run).")
        return 0
    except Exception as exc:  # friendly CLI errors, including API/rate-limit errors
        print(f"fetch_artwork failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
