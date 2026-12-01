"""Offline tests for the SQLite -> hosted Postgres/SQLite migration."""

from __future__ import annotations

import contextlib
import io
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sqlalchemy import func, select

from hosted.db import make_engine, make_session_factory, session_scope
from hosted.migrate import (
    MigrationError,
    count_local_streams,
    main,
    migrate_database,
)
from hosted.models import ImportJob, Stream, User
from hosted.repository import get_user, load_streams_frame
from spotify_history.db import insert_streams, make_stream


def local_rows() -> list[tuple[object, ...] | None]:
    return [
        make_stream(
            "2023-01-01T10:00:00Z",
            "spotify:track:a",
            "Song A",
            "Artist",
            "Album",
            200_000,
            "extended_history",
        ),
        make_stream(
            "2023-01-02T10:00:00Z",
            "spotify:track:b",
            "Song B",
            "Artist",
            "Album",
            180_000,
            "api",
        ),
        make_stream(
            "2023-01-03T10:00:00Z",
            "spotify:track:c",
            "Song C",
            "Other",
            "Album",
            160_000,
            "extended_history",
        ),
    ]


class MigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.local = self.root / "spotify_history.db"
        insert_streams(local_rows(), db_path=self.local)
        self.hosted_path = self.root / "hosted.db"
        self.hosted_url = f"sqlite:///{self.hosted_path.as_posix()}"
        self.addCleanup(self._dispose)

    def _dispose(self) -> None:
        if getattr(self, "_engine", None) is not None:
            self._engine.dispose()

    def test_counts_local_rows(self) -> None:
        self.assertEqual(count_local_streams(self.local), 3)

    def test_migrates_all_rows_into_one_user(self) -> None:
        summary = migrate_database(
            self.local, self.hosted_url, "spotify-user", display_name="Listener"
        )
        self.assertEqual(summary["rows_found"], 3)
        self.assertEqual(summary["rows_prepared"], 3)
        self.assertEqual(summary["rows_written"], 3)
        self.assertEqual(summary["tracks_created"], 3)
        self.assertEqual(summary["status"], "complete")

        self._engine = make_engine(self.hosted_url)
        factory = make_session_factory(self._engine)
        with session_scope(factory) as session:
            user = get_user(session, "spotify-user")
            self.assertEqual(user.display_name, "Listener")
            frame = load_streams_frame(session, user.id)
            self.assertEqual(len(frame), 3)
            self.assertEqual(
                list(frame["track_uri"]),
                ["spotify:track:c", "spotify:track:b", "spotify:track:a"],
            )
            job = session.scalar(select(ImportJob))
            self.assertEqual(job.status, "complete")
            self.assertEqual(job.rows_written, 3)
            self.assertTrue(job.filename.startswith("sqlite:"))

    def test_migration_is_idempotent(self) -> None:
        migrate_database(self.local, self.hosted_url, "spotify-user")
        second = migrate_database(
            self.local, self.hosted_url, "spotify-user", batch_size=1
        )
        self.assertEqual(second["rows_prepared"], 3)
        self.assertEqual(second["rows_written"], 0)
        self.assertEqual(second["duplicates"], 3)
        self.assertEqual(second["tracks_created"], 0)

        engine = make_engine(self.hosted_url)
        try:
            factory = make_session_factory(engine)
            with session_scope(factory) as session:
                self.assertEqual(
                    session.scalar(select(func.count()).select_from(Stream)), 3
                )
                self.assertEqual(
                    session.scalar(select(func.count()).select_from(User)), 1
                )
                self.assertEqual(
                    session.scalar(select(func.count()).select_from(ImportJob)), 2
                )
        finally:
            engine.dispose()

    def test_dry_run_does_not_touch_the_host(self) -> None:
        summary = migrate_database(
            self.local, self.hosted_url, "spotify-user", dry_run=True
        )
        self.assertEqual(summary["rows_found"], 3)
        self.assertEqual(summary["status"], "dry-run")
        self.assertFalse(self.hosted_path.exists())

    def test_missing_local_database_is_a_clear_error(self) -> None:
        with self.assertRaises(MigrationError):
            migrate_database(
                self.root / "missing.db", self.hosted_url, "spotify-user"
            )

    def test_sqlite_file_without_streams_table_is_rejected(self) -> None:
        empty = self.root / "empty.db"
        sqlite3.connect(empty).close()
        with self.assertRaises(MigrationError) as caught:
            count_local_streams(empty)
        self.assertIn("streams table", str(caught.exception))

    def test_empty_spotify_user_id_is_rejected(self) -> None:
        with self.assertRaises(MigrationError):
            migrate_database(self.local, self.hosted_url, "  ")

    def test_cli_reads_the_database_url_from_an_env_file(self) -> None:
        env_file = self.root / "hosted.env"
        env_file.write_text(
            f"DATABASE_URL={self.hosted_url}\n", encoding="utf-8"
        )
        with mock.patch.dict(os.environ, {}, clear=True):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                code = main(
                    [
                        "--source",
                        str(self.local),
                        "--spotify-user-id",
                        "cli-user",
                        "--env-file",
                        str(env_file),
                    ]
                )
        self.assertEqual(code, 0)
        self.assertIn("complete", output.getvalue())
        self.assertTrue(self.hosted_path.exists())

    def test_cli_dry_run_needs_no_database_url(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            with contextlib.redirect_stdout(io.StringIO()):
                code = main(
                    [
                        "--source",
                        str(self.local),
                        "--spotify-user-id",
                        "cli-user",
                        "--dry-run",
                    ]
                )
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
