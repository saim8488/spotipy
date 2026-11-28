"""Bulk-import Spotify Extended Streaming History JSON files into SQLite.

Usage:
    python import_extended_history.py data

Finds Streaming_History_Audio*.json (extended) and StreamingHistory*.json
(basic, roughly the last year) files, converts timestamps to ISO-8601 UTC, and
inserts rows with INSERT OR IGNORE so API/export overlap is safe.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import pandas as pd

from spotify_history.config import DATA_DIR, DB_PATH
from spotify_history.db import insert_streams, make_stream
from spotify_history.utils import chunks, clean_text, normalize_utc_timestamp, synthetic_uri

TS_COL = "ts"
URI_COL = "spotify_track_uri"
NAME_COL = "master_metadata_track_name"
ARTIST_COL = "master_metadata_album_artist_name"
ALBUM_COL = "master_metadata_album_album_name"
MS_COL = "ms_played"
NEEDED_COLUMNS = (TS_COL, URI_COL, NAME_COL, ARTIST_COL, ALBUM_COL, MS_COL)


def find_files(folder: Path, *, recursive: bool = True) -> list[Path]:
    """Locate extended and basic Spotify history exports (case-insensitive)."""
    iterator = folder.rglob("*.json") if recursive else folder.glob("*.json")
    return sorted(
        path
        for path in iterator
        if (
            "streaming_history_audio" in path.name.lower()
            or path.name.lower().startswith("streaminghistory")
        )
    )


def parse_file(
    path: Path,
    *,
    exclude_skips: bool,
    min_ms: int,
    keep_missing_uri: bool,
    min_date: str | None = None,
) -> tuple[list[tuple[Any, ...]], dict[str, int]]:
    """Return normalized rows plus per-file skip counters."""
    stats = {"read": 0, "no_uri": 0, "short": 0, "bad_ts": 0, "too_old": 0}

    with path.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if isinstance(payload, dict):
        payload = payload.get("streams", [])
    frame = pd.DataFrame(payload)

    # Spotify's basic export uses endTime/trackName/artistName/msPlayed and has
    # no track URI; synthesize one so those plays still deduplicate cleanly.
    if TS_COL not in frame.columns and "endTime" in frame.columns:
        frame = frame.rename(
            columns={
                "endTime": TS_COL,
                "artistName": ARTIST_COL,
                "trackName": NAME_COL,
                "msPlayed": MS_COL,
            }
        )
        keep_missing_uri = True

    stats["read"] = len(frame)
    for column in NEEDED_COLUMNS:
        if column not in frame.columns:
            frame[column] = None

    # Podcasts and local files commonly have no track URI.
    missing_uri = frame[URI_COL].isna() | (
        frame[URI_COL].astype(str).str.strip().isin({"", "None", "nan"})
    )
    stats["no_uri"] = int(missing_uri.sum())
    if not keep_missing_uri:
        frame = frame[~missing_uri]

    duration = pd.to_numeric(frame[MS_COL], errors="coerce").fillna(0)
    if exclude_skips:
        short = duration < min_ms
        stats["short"] = int(short.sum())
        frame = frame[~short]
        duration = duration[~short]

    timestamps = frame[TS_COL].apply(normalize_utc_timestamp)
    bad_ts = timestamps.isna()
    stats["bad_ts"] = int(bad_ts.sum())
    frame = frame[~bad_ts]
    timestamps = timestamps[~bad_ts]
    duration = duration[~bad_ts]

    if min_date:
        too_old = timestamps < min_date
        stats["too_old"] = int(too_old.sum())
        frame = frame[~too_old]
        timestamps = timestamps[~too_old]
        duration = duration[~too_old]

    rows: list[tuple[Any, ...]] = []
    for (_, record), timestamp, ms in zip(frame.iterrows(), timestamps, duration):
        track_name = clean_text(record[NAME_COL])
        artist_name = clean_text(record[ARTIST_COL])
        album_name = clean_text(record[ALBUM_COL])
        uri = clean_text(record[URI_COL])
        if not uri:
            # Deterministic synthetic key keeps these rows deduplicable.
            uri = synthetic_uri(timestamp, track_name, artist_name)
            track_name = track_name or "(unknown track)"
            artist_name = artist_name or "(unknown artist)"
            album_name = album_name or "(unknown album)"

        row = make_stream(
            played_at=timestamp,
            track_uri=uri,
            track_name=track_name,
            artist_name=artist_name,
            album_name=album_name,
            ms_played=ms,
            source="extended_history",
        )
        if row:
            rows.append(row)
    return rows, stats


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", nargs="?", default=str(DATA_DIR), help="folder with the JSON files")
    parser.add_argument("--db", default=str(DB_PATH), help="path to the SQLite database")
    parser.add_argument(
        "--exclude-skips",
        action="store_true",
        help=f"drop plays shorter than --min-ms (default {30000} ms)",
    )
    parser.add_argument("--min-ms", type=int, default=30000, help="short-play threshold")
    parser.add_argument(
        "--min-date",
        default=None,
        help="ignore plays before this UTC date (YYYY-MM-DD); useful for bad export rows",
    )
    parser.add_argument(
        "--keep-missing-uri",
        action="store_true",
        help="keep podcasts/local files with a deterministic synthetic URI",
    )
    parser.add_argument(
        "--prefer-extended",
        action="store_true",
        help="replace ms_played on matching 'api' rows with real history durations",
    )
    parser.add_argument("--no-recursive", action="store_true", help="do not search subfolders")
    parser.add_argument("--dry-run", action="store_true", help="parse but do not write")
    args = parser.parse_args()

    min_date = None
    if args.min_date:
        min_date = normalize_utc_timestamp(args.min_date)
        if not min_date:
            print(f"Invalid --min-date: {args.min_date}", file=sys.stderr)
            return 1

    folder = Path(args.folder).expanduser()
    files = find_files(folder, recursive=not args.no_recursive)
    if not files:
        print(
            f"No StreamingHistory*.json or Streaming_History_Audio*.json files "
            f"found in {folder}. Unzip Spotify's data export into that folder "
            "and try again.",
            file=sys.stderr,
        )
        return 1

    totals = {
        "read": 0, "no_uri": 0, "short": 0, "bad_ts": 0,
        "too_old": 0, "prepared": 0, "written": 0,
    }
    for path in files:
        try:
            rows, stats = parse_file(
                path,
                exclude_skips=args.exclude_skips,
                min_ms=args.min_ms,
                keep_missing_uri=args.keep_missing_uri,
                min_date=min_date,
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(f"Warning: could not parse {path}: {exc}", file=sys.stderr)
            continue

        for key, value in stats.items():
            totals[key] += value
        totals["prepared"] += len(rows)
        if not args.dry_run:
            for batch in chunks(rows):
                totals["written"] += insert_streams(
                    batch, db_path=args.db, prefer_extended=args.prefer_extended
                )
        print(f"Processed {path.name}: {len(rows):,} usable rows")

    print("\nExtended history import summary")
    print(f"  Files found:                 {len(files):,}")
    print(f"  Rows read:                   {totals['read']:,}")
    print(f"  Skipped (no track URI):      {totals['no_uri']:,}")
    print(f"  Skipped (shorter than min):  {totals['short']:,}")
    print(f"  Skipped (invalid timestamp): {totals['bad_ts']:,}")
    print(f"  Skipped (before --min-date): {totals['too_old']:,}")
    print(f"  Rows prepared:               {totals['prepared']:,}")
    if args.dry_run:
        print("  Dry run: nothing was written.")
    else:
        print(f"  Rows written:                {totals['written']:,}")
        print(f"  Duplicates ignored:          {totals['prepared'] - totals['written']:,}")
        print(f"  Database:                    {args.db}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
