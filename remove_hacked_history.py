"""Remove the unauthorised November 2024 plays from the local database.

The account was used by someone else on 2024-11-07/08 UTC. Those two days are
dominated by pop, reggaeton, hip-hop, R&B, and EDM artists that never appear
anywhere else in the history. This script removes rows for those out-of-profile
artists while keeping the genuine metal plays from the same two days.

Usage:
    python remove_hacked_history.py            # dry run, changes nothing
    python remove_hacked_history.py --apply    # back up, then delete
"""

from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from spotify_history.config import DB_PATH
from spotify_history.db import connect

WINDOW_START = "2024-11-07T00:00:00Z"
WINDOW_END = "2024-11-09T00:00:00Z"

# Metal plays in the affected window are genuine; keep them.
KEEP_ARTISTS = frozenset(
    {
        "Death",
        "Dawn",
        "Dissection",
        "Immortal",
        "Opeth",
        "Silent Planet",
    }
)


def suspect_artists(db_path: Path) -> list[str]:
    """Return every artist from the affected window except the known-good ones."""
    conn = connect(db_path, readonly=True)
    try:
        rows = conn.execute(
            "SELECT DISTINCT artist_name FROM streams "
            "WHERE played_at >= ? AND played_at < ? AND artist_name IS NOT NULL "
            "ORDER BY artist_name",
            (WINDOW_START, WINDOW_END),
        ).fetchall()
    finally:
        conn.close()
    return sorted({row[0] for row in rows if row[0] not in KEEP_ARTISTS})


def affected_rows(db_path: Path, artists: list[str]) -> tuple[int, float]:
    """Count rows and minutes that would be deleted."""
    if not artists:
        return 0, 0.0
    placeholders = ", ".join("?" for _ in artists)
    conn = connect(db_path, readonly=True)
    try:
        row = conn.execute(
            f"SELECT COUNT(*), COALESCE(SUM(ms_played), 0) FROM streams "
            f"WHERE artist_name IN ({placeholders})",
            artists,
        ).fetchone()
    finally:
        conn.close()
    return int(row[0]), float(row[1]) / 60_000


def backup_database(db_path: Path) -> Path:
    """Create a consistent SQLite backup, including WAL contents."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    backup = db_path.with_name(f"{db_path.name}.backup-{stamp}")
    source = sqlite3.connect(db_path)
    target = sqlite3.connect(backup)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    return backup


def delete_rows(db_path: Path, artists: list[str]) -> int:
    """Delete all streams by the supplied artists inside a transaction."""
    if not artists:
        return 0
    placeholders = ", ".join("?" for _ in artists)
    conn = connect(db_path)
    try:
        with conn:
            cursor = conn.execute(
                f"DELETE FROM streams WHERE artist_name IN ({placeholders})", artists
            )
            deleted = cursor.rowcount
    finally:
        conn.close()
    return int(deleted)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=str(DB_PATH), help="path to the SQLite database")
    parser.add_argument(
        "--apply", action="store_true", help="create a backup and actually delete the rows"
    )
    args = parser.parse_args()

    db_path = Path(args.db).expanduser()
    if not db_path.exists():
        parser.error(f"database not found: {db_path}")

    artists = suspect_artists(db_path)
    rows, minutes = affected_rows(db_path, artists)
    print(f"Affected window: {WINDOW_START} to {WINDOW_END} (UTC)")
    print(f"Out-of-profile artists: {len(artists)}")
    print(f"Rows to remove: {rows:,} ({minutes:,.1f} minutes)")
    print("Artists: " + ", ".join(artists))
    if not args.apply:
        print("\nDry run only. Re-run with --apply to back up and delete.")
        return 0

    backup = backup_database(db_path)
    print(f"\nBackup saved to: {backup}")
    deleted = delete_rows(db_path, artists)
    print(f"Deleted rows: {deleted:,}")
    remaining, remaining_minutes = affected_rows(db_path, artists)
    print(f"Remaining rows for these artists: {remaining:,} ({remaining_minutes:,.1f} minutes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
