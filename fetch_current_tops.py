"""Fetch ranked top-track/top-artist snapshots for all three Spotify time ranges.

Snapshots are saved as JSON under data/tops/ and printed as ranked tables.
They are a point-in-time view (Spotify computes them), not stored in `streams`.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from spotify_history.config import TOPS_DIR, configure_console
from spotify_history.db import upsert_media
from spotify_history.spotify_api import api_call, get_client
from spotify_history.utils import (
    artwork_from_artist,
    artwork_from_track,
    first_image,
    primary_artist,
)

TERMS = ("short_term", "medium_term", "long_term")
TERM_LABELS = {
    "short_term": "4 weeks",
    "medium_term": "6 months",
    "long_term": "~1 year",
}


def track_items(tracks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for rank, track in enumerate(tracks, start=1):
        album = track.get("album") or {}
        items.append(
            {
                "rank": rank,
                "track": track.get("name"),
                "artist": primary_artist(track),
                "album": album.get("name"),
                "cover": first_image(album.get("images")),
                "popularity": track.get("popularity"),
                "uri": track.get("uri"),
            }
        )
    return items


def artist_items(artists: list[dict[str, Any]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for rank, artist in enumerate(artists, start=1):
        items.append(
            {
                "rank": rank,
                "artist": artist.get("name"),
                "photo": first_image(artist.get("images")),
                "popularity": artist.get("popularity"),
                "followers": (artist.get("followers") or {}).get("total"),
                "genres": ", ".join(artist.get("genres") or []),
                "uri": artist.get("uri"),
            }
        )
    return items


def show(title: str, items: list[dict[str, Any]]) -> None:
    print(f"\n=== {title} ===")
    if not items:
        print("(no data)")
        return
    print(pd.DataFrame(items).to_string(index=False))


def main() -> int:
    configure_console()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=20, help="items per list (max 50)")
    parser.add_argument("--terms", nargs="*", choices=TERMS, default=list(TERMS))
    parser.add_argument("--out-dir", default=str(TOPS_DIR), help="snapshot output folder")
    args = parser.parse_args()

    limit = min(max(args.limit, 1), 50)
    fetched_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    snapshot: dict[str, Any] = {
        "fetched_at": fetched_at,
        "limit": limit,
        "terms": {},
    }

    try:
        sp = get_client()
        media_rows: list[tuple[str, str, str]] = []
        for term in args.terms:
            label = TERM_LABELS[term]
            tracks = api_call(
                f"top tracks ({label})",
                sp.current_user_top_tracks,
                limit=limit,
                time_range=term,
            ).get("items", [])
            artists = api_call(
                f"top artists ({label})",
                sp.current_user_top_artists,
                limit=limit,
                time_range=term,
            ).get("items", [])

            media_rows.extend(
                artwork for track in tracks for artwork in artwork_from_track(track)
            )
            media_rows.extend(
                artwork for artist in artists for artwork in artwork_from_artist(artist)
            )
            top_tracks = track_items(tracks)
            top_artists = artist_items(artists)
            snapshot["terms"][term] = {
                "label": label,
                "tracks": top_tracks,
                "artists": top_artists,
            }
            show(f"Top tracks — {label} ({term})", top_tracks)
            show(f"Top artists — {label} ({term})", top_artists)

        artwork_written = upsert_media(media_rows)
        print(f"\nArtwork entries cached: {artwork_written}")
        out_dir = Path(args.out_dir).expanduser()
        out_dir.mkdir(parents=True, exist_ok=True)
        out_file = out_dir / f"tops_{fetched_at.replace(':', '-')}.json"
        out_file.write_text(
            json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        print(f"\nSnapshot saved to {out_file}")
        return 0
    except Exception as exc:  # friendly CLI errors, including API/rate-limit errors
        print(f"fetch_current_tops failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
