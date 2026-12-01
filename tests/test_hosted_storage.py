"""Offline tests for the hosted database layer and per-user repository."""

from __future__ import annotations

import unittest

from sqlalchemy import func, select

from hosted.crypto import TokenCipher
from hosted.db import (
    init_db,
    make_engine,
    make_session_factory,
    normalize_database_url,
    session_scope,
)
from hosted.models import ImportJob, SpotifyAccount, Stream, Track, User
from hosted.repository import (
    count_streams,
    delete_user,
    finish_import,
    get_or_create_user,
    get_user,
    latest_played_at,
    load_refresh_token,
    load_streams_frame,
    save_refresh_token,
    start_import,
    upsert_streams,
)


def stream(
    played_at: str,
    uri: str,
    *,
    name: str = "Song",
    artist: str = "Artist",
    album: str = "Album",
    ms: int = 200_000,
    source: str = "extended_history",
) -> tuple[str, str, str, str, str, int, str]:
    return (played_at, uri, name, artist, album, ms, source)


class HostedDatabaseTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = make_engine("sqlite://")
        init_db(self.engine)
        self.factory = make_session_factory(self.engine)
        self.cipher = TokenCipher(TokenCipher.generate_key())

    def tearDown(self) -> None:
        self.engine.dispose()

    def make_user(self, spotify_id: str = "spotify-user") -> User:
        with session_scope(self.factory) as session:
            return get_or_create_user(
                session, spotify_id, display_name="Test Listener"
            )


class DatabaseTests(HostedDatabaseTestCase):
    def test_normalizes_legacy_postgres_scheme(self) -> None:
        self.assertEqual(
            normalize_database_url("postgres://u:p@host/db"),
            "postgresql://u:p@host/db",
        )
        self.assertEqual(
            normalize_database_url("postgresql://u:p@host/db"),
            "postgresql://u:p@host/db",
        )

    def test_init_creates_every_table(self) -> None:
        names = set(self.engine.dialect.get_table_names(self.engine.connect()))
        self.assertEqual(
            names, {"users", "spotify_accounts", "tracks", "streams", "imports"}
        )

    def test_sqlite_foreign_keys_are_enabled(self) -> None:
        with session_scope(self.factory) as session:
            enabled = session.scalar(select(func.count()).select_from(User))
            self.assertEqual(enabled, 0)
            from sqlalchemy import text

            self.assertEqual(session.execute(text("PRAGMA foreign_keys")).scalar(), 1)

    def test_session_scope_rolls_back_on_error(self) -> None:
        with self.assertRaises(RuntimeError):
            with session_scope(self.factory) as session:
                session.add(User(spotify_user_id="ghost"))
                raise RuntimeError("boom")
        with session_scope(self.factory) as session:
            self.assertIsNone(get_user(session, "ghost"))


class UserTests(HostedDatabaseTestCase):
    def test_get_or_create_updates_profile_fields(self) -> None:
        with session_scope(self.factory) as session:
            user = get_or_create_user(session, "abc", display_name="Old")
            self.assertEqual(user.display_name, "Old")
            user_id = user.id

        with session_scope(self.factory) as session:
            again = get_or_create_user(
                session, "abc", display_name="New", email="a@example.com"
            )
            self.assertEqual(again.id, user_id)
            self.assertEqual(again.display_name, "New")
            self.assertEqual(again.email, "a@example.com")
            # A missing value must not wipe an existing field.
            third = get_or_create_user(session, "abc", display_name=None)
            self.assertEqual(third.display_name, "New")

    def test_spotify_ids_are_unique(self) -> None:
        self.make_user("dupe")
        with self.assertRaises(Exception):
            with session_scope(self.factory) as session:
                session.add(User(spotify_user_id="dupe"))


class TokenTests(HostedDatabaseTestCase):
    def test_refresh_token_is_encrypted_at_rest(self) -> None:
        user = self.make_user()
        with session_scope(self.factory) as session:
            save_refresh_token(
                session, user.id, self.cipher, "super-secret", scopes="streaming"
            )
        with session_scope(self.factory) as session:
            stored = session.get(SpotifyAccount, user.id)
            self.assertIsNotNone(stored)
            self.assertNotIn("super-secret", stored.refresh_token or "")
            self.assertEqual(stored.scopes, "streaming")
            self.assertEqual(
                load_refresh_token(session, user.id, self.cipher), "super-secret"
            )

    def test_saving_a_new_token_replaces_the_old_one(self) -> None:
        user = self.make_user()
        with session_scope(self.factory) as session:
            save_refresh_token(session, user.id, self.cipher, "first")
        with session_scope(self.factory) as session:
            save_refresh_token(session, user.id, self.cipher, "second")
        with session_scope(self.factory) as session:
            self.assertEqual(
                load_refresh_token(session, user.id, self.cipher), "second"
            )
            count = session.scalar(
                select(func.count()).select_from(SpotifyAccount)
            )
            self.assertEqual(count, 1)

    def test_no_account_or_token_returns_none(self) -> None:
        user = self.make_user()
        with session_scope(self.factory) as session:
            self.assertIsNone(load_refresh_token(session, user.id, self.cipher))


class StreamTests(HostedDatabaseTestCase):
    def test_inserts_rows_and_counts_them(self) -> None:
        user = self.make_user()
        rows = [
            stream("2024-01-01T10:00:00Z", "spotify:track:a", name="A"),
            stream("2024-01-02T10:00:00Z", "spotify:track:b", name="B", ms=1),
        ]
        with session_scope(self.factory) as session:
            result = upsert_streams(session, user.id, rows)
        self.assertEqual(result["prepared"], 2)
        self.assertEqual(result["written"], 2)
        self.assertEqual(result["tracks_created"], 2)
        with session_scope(self.factory) as session:
            self.assertEqual(count_streams(session, user.id), 2)
            self.assertEqual(
                latest_played_at(session, user.id), "2024-01-02T10:00:00Z"
            )

    def test_duplicate_rows_in_one_batch_are_collapsed(self) -> None:
        user = self.make_user()
        rows = [
            stream("2024-01-01T10:00:00Z", "spotify:track:a", ms=1),
            stream("2024-01-01T10:00:00Z", "spotify:track:a", ms=200_000),
        ]
        with session_scope(self.factory) as session:
            result = upsert_streams(session, user.id, rows)
        self.assertEqual(result["prepared"], 1)
        with session_scope(self.factory) as session:
            frame = load_streams_frame(session, user.id)
        self.assertEqual(len(frame), 1)

    def test_reimport_is_idempotent(self) -> None:
        user = self.make_user()
        rows = [stream("2024-01-01T10:00:00Z", "spotify:track:a")]
        with session_scope(self.factory) as session:
            upsert_streams(session, user.id, rows)
        with session_scope(self.factory) as session:
            result = upsert_streams(session, user.id, rows)
            self.assertEqual(result["written"], 0)
            self.assertEqual(count_streams(session, user.id), 1)

    def test_reimporting_api_rows_is_idempotent(self) -> None:
        user = self.make_user()
        rows = [
            stream("2024-01-01T10:00:00Z", "spotify:track:a", source="api")
        ]
        with session_scope(self.factory) as session:
            upsert_streams(session, user.id, rows)
        with session_scope(self.factory) as session:
            result = upsert_streams(session, user.id, rows)
            self.assertEqual(result["written"], 0)
            self.assertEqual(count_streams(session, user.id), 1)

    def test_extended_history_upgrades_an_api_row(self) -> None:
        user = self.make_user()
        played_at = "2024-01-01T10:00:00Z"
        with session_scope(self.factory) as session:
            upsert_streams(
                session,
                user.id,
                [stream(played_at, "spotify:track:a", ms=1000, source="api")],
            )
        with session_scope(self.factory) as session:
            upsert_streams(
                session,
                user.id,
                [
                    stream(
                        played_at,
                        "spotify:track:a",
                        ms=234_000,
                        source="extended_history",
                    )
                ],
            )
        with session_scope(self.factory) as session:
            frame = load_streams_frame(session, user.id)
        self.assertEqual(len(frame), 1)
        self.assertEqual(int(frame.iloc[0]["ms_played"]), 234_000)
        self.assertEqual(frame.iloc[0]["source"], "extended_history")

    def test_api_row_never_overwrites_extended_history(self) -> None:
        user = self.make_user()
        played_at = "2024-01-01T10:00:00Z"
        with session_scope(self.factory) as session:
            upsert_streams(
                session,
                user.id,
                [stream(played_at, "spotify:track:a", ms=234_000)],
            )
        with session_scope(self.factory) as session:
            upsert_streams(
                session,
                user.id,
                [stream(played_at, "spotify:track:a", ms=1000, source="api")],
            )
        with session_scope(self.factory) as session:
            frame = load_streams_frame(session, user.id)
        self.assertEqual(int(frame.iloc[0]["ms_played"]), 234_000)
        self.assertEqual(frame.iloc[0]["source"], "extended_history")

    def test_prefer_extended_false_keeps_existing_rows(self) -> None:
        user = self.make_user()
        played_at = "2024-01-01T10:00:00Z"
        with session_scope(self.factory) as session:
            upsert_streams(
                session,
                user.id,
                [stream(played_at, "spotify:track:a", ms=234_000)],
            )
        with session_scope(self.factory) as session:
            upsert_streams(
                session,
                user.id,
                [stream(played_at, "spotify:track:a", ms=1, source="api")],
                prefer_extended=False,
            )
        with session_scope(self.factory) as session:
            frame = load_streams_frame(session, user.id)
        self.assertEqual(int(frame.iloc[0]["ms_played"]), 234_000)

    def test_users_cannot_see_each_others_streams(self) -> None:
        first = self.make_user("first")
        second = self.make_user("second")
        with session_scope(self.factory) as session:
            upsert_streams(
                session, first.id, [stream("2024-01-01T10:00:00Z", "spotify:track:a")]
            )
            upsert_streams(
                session, second.id, [stream("2024-01-02T10:00:00Z", "spotify:track:b")]
            )
        with session_scope(self.factory) as session:
            first_frame = load_streams_frame(session, first.id)
            second_frame = load_streams_frame(session, second.id)
            self.assertEqual(count_streams(session, first.id), 1)
            self.assertEqual(count_streams(session, second.id), 1)
        self.assertEqual(list(first_frame["track_uri"]), ["spotify:track:a"])
        self.assertEqual(list(second_frame["track_uri"]), ["spotify:track:b"])

    def test_track_metadata_is_shared_between_users(self) -> None:
        first = self.make_user("first")
        second = self.make_user("second")
        with session_scope(self.factory) as session:
            upsert_streams(
                session, first.id, [stream("2024-01-01T10:00:00Z", "spotify:track:a")]
            )
        with session_scope(self.factory) as session:
            result = upsert_streams(
                session, second.id, [stream("2024-01-02T10:00:00Z", "spotify:track:a")]
            )
            self.assertEqual(result["tracks_created"], 0)
            self.assertEqual(session.scalar(select(func.count()).select_from(Track)), 1)

    def test_date_bounds_are_inclusive_start_exclusive_end(self) -> None:
        user = self.make_user()
        rows = [
            stream("2024-01-01T00:00:00Z", "spotify:track:a"),
            stream("2024-01-02T00:00:00Z", "spotify:track:b"),
            stream("2024-01-03T00:00:00Z", "spotify:track:c"),
        ]
        with session_scope(self.factory) as session:
            upsert_streams(session, user.id, rows)
        with session_scope(self.factory) as session:
            frame = load_streams_frame(
                session,
                user.id,
                start_iso="2024-01-02T00:00:00Z",
                end_iso="2024-01-03T00:00:00Z",
            )
        self.assertEqual(list(frame["track_uri"]), ["spotify:track:b"])

    def test_frame_columns_match_the_local_streams_table(self) -> None:
        user = self.make_user()
        with session_scope(self.factory) as session:
            upsert_streams(
                session, user.id, [stream("2024-01-01T10:00:00Z", "spotify:track:a")]
            )
        with session_scope(self.factory) as session:
            frame = load_streams_frame(session, user.id)
        self.assertEqual(
            list(frame.columns),
            [
                "played_at",
                "track_uri",
                "track_name",
                "artist_name",
                "album_name",
                "ms_played",
                "source",
            ],
        )
        self.assertEqual(frame.iloc[0]["track_name"], "Song")

    def test_negative_and_missing_durations_are_clamped(self) -> None:
        user = self.make_user()
        rows = [
            stream("2024-01-01T10:00:00Z", "spotify:track:a", ms=-50),
            stream("2024-01-02T10:00:00Z", "spotify:track:b", ms=0),
        ]
        with session_scope(self.factory) as session:
            upsert_streams(session, user.id, rows)
        with session_scope(self.factory) as session:
            frame = load_streams_frame(session, user.id)
        self.assertTrue((frame["ms_played"] >= 0).all())

    def test_unknown_source_is_rejected(self) -> None:
        user = self.make_user()
        with self.assertRaises(ValueError):
            with session_scope(self.factory) as session:
                upsert_streams(
                    session,
                    user.id,
                    [stream("2024-01-01T10:00:00Z", "spotify:track:a", source="magic")],
                )

    def test_rows_without_timestamp_or_uri_are_skipped(self) -> None:
        user = self.make_user()
        rows = [
            stream("", "spotify:track:a"),
            stream("2024-01-01T10:00:00Z", ""),
            stream("2024-01-02T10:00:00Z", "spotify:track:b"),
        ]
        with session_scope(self.factory) as session:
            result = upsert_streams(session, user.id, rows)
        self.assertEqual(result["prepared"], 1)

    def test_empty_input_is_a_no_op(self) -> None:
        user = self.make_user()
        with session_scope(self.factory) as session:
            result = upsert_streams(session, user.id, [])
        self.assertEqual(result, {"prepared": 0, "written": 0, "tracks_created": 0})


class DeleteTests(HostedDatabaseTestCase):
    def test_deleting_a_user_cascades_to_their_data(self) -> None:
        user = self.make_user()
        other = self.make_user("other")
        with session_scope(self.factory) as session:
            save_refresh_token(session, user.id, self.cipher, "token")
            upsert_streams(
                session, user.id, [stream("2024-01-01T10:00:00Z", "spotify:track:a")]
            )
            upsert_streams(
                session,
                other.id,
                [stream("2024-01-02T10:00:00Z", "spotify:track:b")],
            )
            start_import(session, user.id, "export.zip")
        with session_scope(self.factory) as session:
            self.assertTrue(delete_user(session, user.id))
        with session_scope(self.factory) as session:
            self.assertIsNone(get_user(session, "spotify-user"))
            self.assertEqual(
                session.scalar(select(func.count()).select_from(Stream)), 1
            )
            self.assertEqual(
                session.scalar(select(func.count()).select_from(SpotifyAccount)), 0
            )
            self.assertEqual(
                session.scalar(select(func.count()).select_from(ImportJob)), 0
            )

    def test_deleting_unknown_user_returns_false(self) -> None:
        with session_scope(self.factory) as session:
            self.assertFalse(delete_user(session, 999))


class ImportJobTests(HostedDatabaseTestCase):
    def test_import_job_lifecycle(self) -> None:
        user = self.make_user()
        with session_scope(self.factory) as session:
            job = start_import(session, user.id, "Streaming_History_Audio_0.json")
            job_id = job.id
            self.assertEqual(job.status, "running")
        with session_scope(self.factory) as session:
            job = session.get(ImportJob, job_id)
            finish_import(
                session,
                job,
                status="complete",
                rows_read=10,
                rows_prepared=9,
                rows_written=8,
                duplicates=1,
            )
        with session_scope(self.factory) as session:
            job = session.get(ImportJob, job_id)
            self.assertEqual(job.status, "complete")
            self.assertEqual(job.rows_read, 10)
            self.assertEqual(job.rows_prepared, 9)
            self.assertEqual(job.rows_written, 8)
            self.assertEqual(job.duplicates, 1)
            self.assertIsNotNone(job.finished_at)
            self.assertIsNone(job.error)

    def test_failed_import_records_the_error(self) -> None:
        user = self.make_user()
        with session_scope(self.factory) as session:
            job = start_import(session, user.id, "broken.zip")
            finish_import(session, job, status="failed", error="bad archive")
        with session_scope(self.factory) as session:
            job = session.scalar(select(ImportJob))
            self.assertEqual(job.status, "failed")
            self.assertEqual(job.error, "bad archive")


if __name__ == "__main__":
    unittest.main()
