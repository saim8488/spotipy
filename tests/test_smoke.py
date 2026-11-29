"""Offline smoke tests — no Spotify credentials or network required."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timezone

import pandas as pd
from pathlib import Path
from unittest.mock import patch

import fetch_genres
import import_extended_history as importer
import poll_recent
import remove_hacked_history as cleanup
import setup_auth
from spotify_history.analytics import (
    active_streaks,
    album_library,
    artist_library,
    artist_quadrants,
    calendar_heatmap,
    discovery_curve,
    discovery_split,
    genre_diversity,
    genre_rows,
    genre_share_table,
    genre_summary,
    library_search_mask,
    library_suggestions,
    listening_dna,
    listening_sessions,
    monthly_summary,
    share_table,
    top_artist_months,
    top_song_each_month,
    track_library,
    track_loyalty_bins,
)
from spotify_history.config import ConfigError
from spotify_history.db import (
    connect,
    db_fingerprint,
    insert_streams,
    load_artist_genres,
    load_media,
    make_stream,
    upsert_artist_genres,
    upsert_media,
)
from spotify_history.genres import load_all_genres
from spotify_history.utils import (
    SpotifyRateLimit,
    artwork_from_track,
    date_range_bounds,
    normalize_utc_timestamp,
    retry_call,
)
from spotipy.exceptions import SpotifyException


class TimestampTests(unittest.TestCase):
    def test_variants(self) -> None:
        self.assertEqual(
            normalize_utc_timestamp("2024-01-02T03:04:05Z"), "2024-01-02T03:04:05Z"
        )
        self.assertEqual(
            normalize_utc_timestamp("2024-01-02T03:04:05.123Z"), "2024-01-02T03:04:05Z"
        )
        self.assertEqual(
            normalize_utc_timestamp("2024-01-02T05:04:05+02:00"), "2024-01-02T03:04:05Z"
        )
        self.assertIsNone(normalize_utc_timestamp(""))
        self.assertIsNone(normalize_utc_timestamp("not-a-date"))


class DatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "test.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_db_fingerprint_changes_on_write(self) -> None:
        before = db_fingerprint(self.db)
        self.assertEqual(db_fingerprint(self.db), before)
        row = make_stream(
            "2024-01-02T03:04:05Z", "spotify:track:1", "Song", "Artist", "Album",
            180000, "api",
        )
        insert_streams([row], db_path=self.db)
        self.assertNotEqual(db_fingerprint(self.db), before)

    def test_dedupe(self) -> None:
        row = make_stream(
            "2024-01-02T03:04:05Z", "spotify:track:1", "Song", "Artist", "Album",
            180000, "api",
        )
        self.assertEqual(insert_streams([row], db_path=self.db), 1)
        self.assertEqual(insert_streams([row], db_path=self.db), 0)
        conn = connect(self.db, readonly=True)
        try:
            with conn:
                rows = conn.execute("SELECT source FROM streams").fetchall()
        finally:
            conn.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "api")

    def test_prefer_extended_updates_duration(self) -> None:
        ts, uri = "2024-01-02T03:04:05Z", "spotify:track:1"
        api_row = make_stream(ts, uri, "Song", "Artist", "Album", 180000, "api")
        ext_row = make_stream(ts, uri, "Song", "Artist", "Album", 220000, "extended_history")
        insert_streams([api_row], db_path=self.db)
        self.assertEqual(insert_streams([ext_row], db_path=self.db), 0)
        self.assertEqual(
            insert_streams([ext_row], db_path=self.db, prefer_extended=True), 1
        )
        conn = connect(self.db, readonly=True)
        try:
            with conn:
                row = conn.execute("SELECT source, ms_played FROM streams").fetchone()
        finally:
            conn.close()
        self.assertEqual(row["source"], "extended_history")
        self.assertEqual(row["ms_played"], 220000)


class ImporterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "Streaming_History_Audio_test_0.json"
        self.path.write_text(
            json.dumps(
                [
                    {
                        "ts": "2024-01-02T03:04:05Z", "spotify_track_uri": "spotify:track:1",
                        "master_metadata_track_name": "Song",
                        "master_metadata_album_artist_name": "Artist",
                        "master_metadata_album_album_name": "Album", "ms_played": 200000,
                    },
                    {
                        "ts": "2024-01-02T04:04:05Z", "spotify_track_uri": None,
                        "master_metadata_track_name": "Podcast",
                        "master_metadata_album_artist_name": "Host", "ms_played": 10000,
                    },
                    {
                        "ts": "2024-01-02T05:04:05Z", "spotify_track_uri": "spotify:track:3",
                        "master_metadata_track_name": "Skipped",
                        "master_metadata_album_artist_name": "Artist", "ms_played": 10000,
                    },
                    {
                        "ts": "oops", "spotify_track_uri": "spotify:track:4",
                        "master_metadata_track_name": "Broken",
                        "master_metadata_album_artist_name": "Artist", "ms_played": 120000,
                    },
                ]
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_filters(self) -> None:
        rows, stats = importer.parse_file(
            self.path, exclude_skips=True, min_ms=30000, keep_missing_uri=False
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            stats, {"read": 4, "no_uri": 1, "short": 1, "bad_ts": 1, "too_old": 0}
        )

    def test_keep_missing_uri_uses_synthetic_key(self) -> None:
        rows, _ = importer.parse_file(
            self.path, exclude_skips=False, min_ms=30000, keep_missing_uri=True
        )
        # valid play, podcast with synthetic URI, and short play (skips not excluded)
        self.assertEqual(len(rows), 3)
        self.assertTrue(any(row[1].startswith("spotify:unknown:") for row in rows))

    def test_min_date_filters_bad_rows(self) -> None:
        old = Path(self.tmp.name) / "Streaming_History_Audio_old.json"
        old.write_text(
            json.dumps(
                [
                    {
                        "ts": "2009-08-16T19:08:36Z", "spotify_track_uri": "spotify:track:old",
                        "master_metadata_track_name": "Old",
                        "master_metadata_album_artist_name": "Artist", "ms_played": 120000,
                    }
                ]
            ),
            encoding="utf-8",
        )
        rows, stats = importer.parse_file(
            old,
            exclude_skips=False,
            min_ms=30000,
            keep_missing_uri=False,
            min_date="2020-01-01T00:00:00Z",
        )
        self.assertEqual(rows, [])
        self.assertEqual(stats["too_old"], 1)

    def test_basic_export_format(self) -> None:
        basic = Path(self.tmp.name) / "StreamingHistory0.json"
        basic.write_text(
            json.dumps(
                [
                    {
                        "endTime": "2024-01-02 03:04",
                        "artistName": "Artist",
                        "trackName": "Song",
                        "msPlayed": 200000,
                    }
                ]
            ),
            encoding="utf-8",
        )
        self.assertIn(basic, importer.find_files(Path(self.tmp.name)))
        rows, stats = importer.parse_file(
            basic, exclude_skips=True, min_ms=30000, keep_missing_uri=False
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            stats, {"read": 1, "no_uri": 1, "short": 0, "bad_ts": 0, "too_old": 0}
        )
        self.assertTrue(rows[0][1].startswith("spotify:unknown:"))
        self.assertEqual(rows[0][2], "Song")
        self.assertEqual(rows[0][3], "Artist")
        self.assertEqual(rows[0][5], 200000)


class MediaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "media.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_upsert_and_load(self) -> None:
        rows = [
            ("album", "Album A", "https://img/album.jpg"),
            ("artist", "Artist A", "https://img/artist.jpg"),
        ]
        self.assertEqual(upsert_media(rows, db_path=self.db), 2)
        self.assertEqual(upsert_media(rows, db_path=self.db), 2)  # replace, still 2 writes
        self.assertEqual(
            load_media(self.db),
            {
                ("album", "Album A"): "https://img/album.jpg",
                ("artist", "Artist A"): "https://img/artist.jpg",
            },
        )

    def test_extract_artwork_from_track(self) -> None:
        rows = artwork_from_track(
            {
                "name": "Song",
                "album": {"name": "Album", "images": [{"url": "https://img/cover.jpg"}]},
                "artists": [
                    {"name": "Artist", "images": [{"url": "https://img/face.jpg"}]}
                ],
            }
        )
        self.assertIn(("track", "Song", "https://img/cover.jpg"), rows)
        self.assertIn(("album", "Album", "https://img/cover.jpg"), rows)
        self.assertIn(("artist", "Artist", "https://img/face.jpg"), rows)


class SetupAuthTests(unittest.TestCase):
    def test_cli_flags_populate_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            with patch.object(setup_auth, "ENV_PATH", env_file):
                args = argparse.Namespace(
                    client_id="test-id", client_secret="test-secret", redirect_uri=None
                )
                values = setup_auth.ensure_env(args)
            self.assertEqual(values["SPOTIPY_CLIENT_ID"], "test-id")
            self.assertEqual(values["SPOTIPY_CLIENT_SECRET"], "test-secret")
            self.assertEqual(
                values["SPOTIPY_REDIRECT_URI"], "http://127.0.0.1:8888/callback"
            )
            self.assertIn("SPOTIPY_CLIENT_ID=", env_file.read_text(encoding="utf-8"))

    def test_missing_flags_give_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            empty_env = {
                "SPOTIPY_CLIENT_ID": "",
                "SPOTIPY_CLIENT_SECRET": "",
                "SPOTIPY_REDIRECT_URI": "",
            }
            with patch.dict(os.environ, empty_env), patch.object(
                setup_auth, "ENV_PATH", env_file
            ), patch.object(setup_auth, "ask", side_effect=ConfigError("missing")):
                with self.assertRaises(ConfigError):
                    setup_auth.ensure_env(argparse.Namespace())


class PollExtractionTests(unittest.TestCase):
    def test_extract_row(self) -> None:
        row = poll_recent.extract_row(
            {
                "played_at": "2024-01-02T03:04:05Z",
                "track": {
                    "uri": "spotify:track:1",
                    "name": "Song",
                    "artists": [{"name": "Artist"}],
                    "album": {"name": "Album"},
                    "duration_ms": 200000,
                },
            }
        )
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "2024-01-02T03:04:05Z")
        self.assertEqual(row[3], "Artist")
        self.assertEqual(row[5], 200000)
        self.assertEqual(row[6], "api")


class AnalyticsTests(unittest.TestCase):
    def sample_frame(self) -> pd.DataFrame:
        rows = [
            ("2024-01-01T10:00:00Z", "spotify:track:1", "One", "Artist A", "Album A", 120_000),
            ("2024-01-01T10:10:00Z", "spotify:track:1", "One", "Artist A", "Album A", 180_000),
            ("2024-01-01T11:00:00Z", "spotify:track:1", "One", "Artist A", "Album A", 120_000),
            ("2024-01-02T10:00:00Z", "spotify:track:2", "Two", "Artist B", "Album B", 60_000),
            ("2024-02-01T10:00:00Z", "spotify:track:3", "Three", "Artist C", "Album C", 240_000),
        ]
        frame = pd.DataFrame(
            rows,
            columns=[
                "played_at", "track_uri", "track_name", "artist_name", "album_name",
                "ms_played",
            ],
        )
        frame["played_dt"] = pd.to_datetime(frame["played_at"], utc=True)
        frame["local_dt"] = frame["played_dt"]
        frame["_minutes"] = frame["ms_played"] / 60_000
        return frame

    def test_share_table_adds_other_slice(self) -> None:
        table = share_table(self.sample_frame(), "artist_name", limit=1)
        self.assertEqual(list(table["artist_name"]), ["Artist A", "Other"])
        self.assertEqual(list(table["Share %"]), [58.3, 41.7])

    def test_monthly_summary(self) -> None:
        monthly = monthly_summary(self.sample_frame())
        self.assertEqual(list(monthly["Minutes"]), [8.0, 4.0])
        self.assertEqual(list(monthly["Streams"]), [4, 1])

    def test_top_artist_months_uses_minutes_column(self) -> None:
        months = top_artist_months(self.sample_frame(), limit=1)
        self.assertEqual(list(months.columns), ["Month", "Artist", "Minutes"])
        self.assertEqual(list(months["Artist"]), ["Artist A"])
        self.assertEqual(list(months["Minutes"]), [7.0])

    def test_calendar_heatmap(self) -> None:
        calendar = calendar_heatmap(self.sample_frame())
        self.assertEqual(
            set(calendar.columns), {"Week", "Day", "Minutes"}
        )
        self.assertEqual(
            calendar["Minutes"].sum(), 12.0
        )

    def test_sessions_respect_gap(self) -> None:
        sessions = listening_sessions(self.sample_frame(), gap_minutes=30)
        self.assertEqual(len(sessions), 4)
        self.assertAlmostEqual(sessions.iloc[0]["Minutes"], 5.0)

    def test_discovery_split_marks_first_plays(self) -> None:
        split = discovery_split(self.sample_frame())
        january = split[split["Month"] == pd.Timestamp("2024-01-01")]
        counts = dict(zip(january["Kind"], january["Streams"]))
        self.assertEqual(counts, {"New track": 2, "Repeat play": 2})

    def test_top_song_each_month(self) -> None:
        table = top_song_each_month(self.sample_frame())
        self.assertEqual(list(table["Month"]), [pd.Timestamp("2024-01-01"), pd.Timestamp("2024-02-01")])
        self.assertEqual(list(table["Track"]), ["One", "Three"])

    def test_library_search_is_case_insensitive(self) -> None:
        tracks = track_library(self.sample_frame())
        columns = ["Track", "Artist", "Album"]
        mask = library_search_mask(tracks, columns, "arTiSt a")
        self.assertEqual(list(tracks.loc[mask, "Track"]), ["One"])
        suggestions = library_suggestions(tracks, columns, "one")
        self.assertEqual(suggestions[0], "One")
        self.assertEqual(library_suggestions(tracks, columns, "arTiSt a")[0], "Artist A")
        self.assertEqual(library_suggestions(tracks, columns, ""), [])

    def test_library_tables(self) -> None:
        frame = self.sample_frame()
        tracks = track_library(frame)
        self.assertEqual(list(tracks["Track"]), ["One", "Two", "Three"])
        self.assertEqual(list(tracks["Plays"]), [3, 1, 1])
        self.assertEqual(list(tracks["Minutes"]), [7.0, 1.0, 4.0])
        self.assertEqual(list(tracks["Discovery rank"]), [1, 2, 3])
        self.assertEqual(tracks.iloc[0]["First heard"], "2024-01-01 10:00")

        artists = artist_library(frame, {"artist a": ["rock", "alternative"]})
        first = artists[artists["Artist"] == "Artist A"].iloc[0]
        self.assertEqual(first["Genres"], "alternative, rock")
        self.assertEqual(first["Tracks"], 1)
        self.assertEqual(first["Albums"], 1)
        self.assertEqual(first["Top track"], "One")
        self.assertEqual(first["Minutes"], 7.0)

        albums = album_library(frame)
        self.assertEqual(len(albums), 3)
        self.assertEqual(list(albums["Artist"]), ["Artist A", "Artist B", "Artist C"])
        self.assertEqual(albums.iloc[0]["Top song"], "One")

    def test_genre_minutes_preserve_total(self) -> None:
        genres = {"artist a": ["metal", "rock"], "Artist B": ["hip hop"], "ARTIST C": ["metal"]}
        rows = genre_rows(self.sample_frame(), genres)
        summary = genre_summary(rows)
        self.assertAlmostEqual(float(summary["Minutes"].sum()), 12.0)
        self.assertEqual(list(summary["Genre"]), ["metal", "rock", "hip hop"])

    def test_genre_share_table(self) -> None:
        genres = {"artist a": ["metal", "rock"], "Artist B": ["hip hop"], "ARTIST C": ["metal"]}
        summary = genre_summary(genre_rows(self.sample_frame(), genres))
        table = genre_share_table(summary, limit=2)
        self.assertEqual(list(table["Genre"]), ["metal", "rock", "Other"])
        self.assertEqual(list(table["Share %"]), [62.5, 29.2, 8.3])

    def test_genre_diversity_and_monthly(self) -> None:
        genres = {"artist a": ["metal", "rock"], "Artist B": ["hip hop"], "ARTIST C": ["metal"]}
        rows = genre_rows(self.sample_frame(), genres)
        diversity = genre_diversity(rows)
        self.assertEqual(list(diversity["Genres"]), [3, 1])
        self.assertEqual(list(diversity["New genres"]), [3, 0])

    def test_artist_quadrants_and_discovery_curve(self) -> None:
        quadrants = artist_quadrants(self.sample_frame())
        self.assertEqual(list(quadrants["Artist"])[:2], ["Artist A", "Artist C"])
        curve = discovery_curve(self.sample_frame())
        self.assertEqual(list(curve["Tracks"]), [2, 3])
        self.assertEqual(list(curve["Artists"]), [2, 3])

    def test_streaks_loyalty_and_dna(self) -> None:
        frame = self.sample_frame()
        self.assertEqual(int(active_streaks(frame).iloc[0]["Days"]), 2)
        bins = track_loyalty_bins(frame)
        self.assertEqual(
            {row.Plays: row.Tracks for row in bins.itertuples(index=False) if row.Tracks},
            {"3-5": 1, "1": 2},
        )
        dna = listening_dna(frame)
        scores = dict(zip(dna["Dimension"], dna["Score"]))
        self.assertEqual(scores["Obsession"], 100.0)
        self.assertEqual(scores["Discovery"], 60.0)
        self.assertEqual(scores["Variety"], 100.0)
        self.assertLess(scores["Consistency"], 10.0)


class GenreCacheTests(unittest.TestCase):
    def test_artist_genres_cache_and_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "history.db"
            rows = [
                make_stream(
                    "2024-01-01T10:00:00Z", "spotify:track:1", "Song", "Opeth",
                    "Album", 180_000, "api",
                ),
                make_stream(
                    "2024-01-01T11:00:00Z", "spotify:track:2", "Song", "Unknown Artist",
                    "Album", 180_000, "api",
                ),
            ]
            insert_streams(rows, db_path=db_path)
            upsert_artist_genres(
                [("opeth", ["death metal"]), ("Unknown Artist", [])], db_path=db_path
            )
            self.assertEqual(load_artist_genres(db_path)["opeth"], ["death metal"])

            override_path = Path(tmp) / "genres.json"
            override_path.write_text(
                json.dumps(
                    {
                        "Opeth": ["progressive metal"],
                        "Unknown Artist": ["manual genre"],
                    }
                ),
                encoding="utf-8",
            )
            combined = load_all_genres(db_path, override_path)
            self.assertEqual(combined["opeth"], ["death metal"])
            self.assertEqual(combined["unknown artist"], ["manual genre"])

            self.assertEqual(fetch_genres.missing_artists(db_path), [])
            self.assertEqual(len(fetch_genres.missing_artists(db_path, refresh=True)), 2)


class DateRangeTests(unittest.TestCase):
    def test_specific_year_bounds(self) -> None:
        now = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)
        self.assertEqual(
            date_range_bounds("Specific year", now, year=2024),
            ("2024-01-01T00:00:00Z", "2025-01-01T00:00:00Z"),
        )

    def test_custom_range_end_is_exclusive(self) -> None:
        now = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)
        self.assertEqual(
            date_range_bounds(
                "Custom range",
                now,
                custom_start=date(2024, 11, 7),
                custom_end=date(2024, 11, 8),
            ),
            ("2024-11-07T00:00:00Z", "2024-11-09T00:00:00Z"),
        )

    def test_reversed_custom_range(self) -> None:
        with self.assertRaises(ValueError):
            date_range_bounds(
                "Custom range",
                datetime.now(timezone.utc),
                custom_start=date(2024, 11, 9),
                custom_end=date(2024, 11, 7),
            )


class HackCleanupTests(unittest.TestCase):
    def test_keeps_metal_but_marks_out_of_profile_artists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "history.db"
            rows = [
                make_stream(
                    "2024-11-07T15:00:00Z", "spotify:track:1", "Pop", "Pop Star",
                    "Album", 180_000, "extended_history",
                ),
                make_stream(
                    "2024-11-07T16:00:00Z", "spotify:track:2", "Metal", "Death",
                    "Album", 300_000, "extended_history",
                ),
                make_stream(
                    "2024-11-10T16:00:00Z", "spotify:track:3", "Pop", "Pop Star",
                    "Album", 180_000, "extended_history",
                ),
            ]
            insert_streams(rows, db_path=db_path)
            self.assertEqual(cleanup.suspect_artists(db_path), ["Pop Star"])
            self.assertEqual(cleanup.affected_rows(db_path, ["Pop Star"]), (2, 6.0))
            self.assertEqual(cleanup.delete_rows(db_path, ["Pop Star"]), 2)

            conn = connect(db_path, readonly=True)
            try:
                remaining = [row[0] for row in conn.execute("SELECT artist_name FROM streams")]
            finally:
                conn.close()
            self.assertEqual(remaining, ["Death"])


class RetryTests(unittest.TestCase):
    def test_long_spotify_rate_limit_fails_fast(self) -> None:
        limited = SpotifyException(
            429, -1, "limited", headers={"Retry-After": "72051"}
        )

        def always_limited() -> None:
            raise limited

        with self.assertRaises(SpotifyRateLimit):
            retry_call("test", always_limited, max_retries=5)

        exhausted = SpotifyException(429, -1, "Max Retries reached")

        def no_header() -> None:
            raise exhausted

        with self.assertRaises(SpotifyRateLimit):
            retry_call("test", no_header, max_retries=5)


if __name__ == "__main__":
    unittest.main()
