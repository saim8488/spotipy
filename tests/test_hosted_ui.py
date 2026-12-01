"""Offline tests for the hosted dashboard's pandas helpers."""

from __future__ import annotations

import unittest
from datetime import date

import pandas as pd

from hosted.ui import (
    HISTORY_COLUMNS,
    daily_table,
    filter_by_dates,
    history_view,
    hourly_table,
    monthly_table,
    prepare_frame,
    resolve_timezone,
    search_frame,
    summary_metrics,
    top_table,
)


def raw_frame() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "played_at": "2024-01-01T23:30:00Z",
                "track_uri": "spotify:track:a",
                "track_name": "Alpha Song",
                "artist_name": "Artist One",
                "album_name": "First",
                "ms_played": 120_000,
                "source": "extended_history",
            },
            {
                "played_at": "2024-01-02T10:00:00Z",
                "track_uri": "spotify:track:b",
                "track_name": "Beta Song",
                "artist_name": "Artist Two",
                "album_name": "Second",
                "ms_played": 60_000,
                "source": "api",
            },
            {
                "played_at": "2024-01-03T10:00:00Z",
                "track_uri": "spotify:track:c",
                "track_name": "Gamma (Live)",
                "artist_name": "Artist One",
                "album_name": "First",
                "ms_played": 180_000,
                "source": "extended_history",
            },
        ]
    )


class TimezoneTests(unittest.TestCase):
    def test_unknown_timezone_falls_back_to_utc(self) -> None:
        self.assertEqual(str(resolve_timezone("Not/AZone")), "UTC")
        self.assertEqual(str(resolve_timezone(None)), "UTC")

    def test_known_timezone_is_used(self) -> None:
        self.assertEqual(str(resolve_timezone("Asia/Kolkata")), "Asia/Kolkata")

    def test_prepare_converts_to_local_time(self) -> None:
        frame = prepare_frame(raw_frame(), "Asia/Kolkata")
        first = frame.iloc[0]
        self.assertEqual(first["day_date"], "2024-01-02")
        self.assertEqual(int(first["hour"]), 5)
        self.assertAlmostEqual(float(first["_minutes"]), 2.0)

    def test_prepare_uses_utc_by_default(self) -> None:
        frame = prepare_frame(raw_frame(), None)
        self.assertEqual(frame.iloc[0]["day_date"], "2024-01-01")
        self.assertEqual(int(frame.iloc[0]["hour"]), 23)

    def test_invalid_timestamps_are_dropped(self) -> None:
        raw = raw_frame()
        raw.loc[0, "played_at"] = "not a date"
        frame = prepare_frame(raw, "UTC")
        self.assertEqual(len(frame), 2)

    def test_empty_frame_keeps_the_columns(self) -> None:
        frame = prepare_frame(pd.DataFrame(), "UTC")
        for column in ("played_dt", "local_dt", "day_date", "hour", "day", "_minutes"):
            self.assertIn(column, frame.columns)


class FilterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.frame = prepare_frame(raw_frame(), "UTC")

    def test_bounds_are_inclusive(self) -> None:
        filtered = filter_by_dates(
            self.frame, date(2024, 1, 1), date(2024, 1, 2)
        )
        self.assertEqual(list(filtered["track_name"]), ["Alpha Song", "Beta Song"])

    def test_one_sided_bounds_work(self) -> None:
        self.assertEqual(
            len(filter_by_dates(self.frame, date(2024, 1, 3), None)), 1
        )
        self.assertEqual(
            len(filter_by_dates(self.frame, None, date(2024, 1, 1))), 1
        )

    def test_no_bounds_keep_everything(self) -> None:
        self.assertEqual(len(filter_by_dates(self.frame, None, None)), 3)

    def test_empty_frame_is_returned_unchanged(self) -> None:
        empty = prepare_frame(pd.DataFrame(), "UTC")
        self.assertTrue(filter_by_dates(empty, date(2024, 1, 1), None).empty)


class SummaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.frame = prepare_frame(raw_frame(), "UTC")

    def test_counts_and_minutes(self) -> None:
        metrics = summary_metrics(self.frame)
        self.assertEqual(metrics["streams"], 3)
        self.assertEqual(metrics["tracks"], 3)
        self.assertEqual(metrics["artists"], 2)
        self.assertEqual(metrics["albums"], 2)
        self.assertEqual(metrics["active_days"], 3)
        self.assertAlmostEqual(metrics["minutes"], 6.0)
        self.assertAlmostEqual(metrics["hours"], 0.1)
        self.assertEqual(metrics["first_day"], "2024-01-01")
        self.assertEqual(metrics["last_day"], "2024-01-03")

    def test_empty_frame_is_zeroed(self) -> None:
        metrics = summary_metrics(prepare_frame(pd.DataFrame(), "UTC"))
        self.assertEqual(metrics["streams"], 0)
        self.assertEqual(metrics["minutes"], 0.0)
        self.assertIsNone(metrics["first_day"])


class SearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.frame = prepare_frame(raw_frame(), "UTC")

    def test_matches_track_artist_and_album_case_insensitively(self) -> None:
        self.assertEqual(len(search_frame(self.frame, "alpha")), 1)
        self.assertEqual(len(search_frame(self.frame, "artist one")), 2)
        self.assertEqual(len(search_frame(self.frame, "SECOND")), 1)

    def test_special_characters_are_literal(self) -> None:
        self.assertEqual(len(search_frame(self.frame, "(live)")), 1)
        self.assertEqual(len(search_frame(self.frame, ".*")), 0)

    def test_blank_query_returns_newest_first(self) -> None:
        result = search_frame(self.frame, "  ")
        self.assertEqual(
            list(result["track_name"]),
            ["Gamma (Live)", "Beta Song", "Alpha Song"],
        )

    def test_limit_truncates(self) -> None:
        self.assertEqual(len(search_frame(self.frame, "", limit=1)), 1)
        self.assertTrue(search_frame(self.frame, "", limit=0).empty)

    def test_empty_frame_is_safe(self) -> None:
        empty = prepare_frame(pd.DataFrame(), "UTC")
        self.assertTrue(search_frame(empty, "anything").empty)


class TableTests(unittest.TestCase):
    def setUp(self) -> None:
        self.frame = prepare_frame(raw_frame(), "Asia/Kolkata")

    def test_history_view_has_readable_columns(self) -> None:
        view = history_view(self.frame)
        self.assertEqual(list(view.columns), HISTORY_COLUMNS)
        self.assertEqual(len(view), 3)
        self.assertEqual(view.iloc[0]["Source"], "Export")
        self.assertIn("2024-01-03", view.iloc[0]["Played at"])

    def test_history_view_empty_frame(self) -> None:
        empty = prepare_frame(pd.DataFrame(), "UTC")
        view = history_view(empty)
        self.assertEqual(list(view.columns), HISTORY_COLUMNS)
        self.assertTrue(view.empty)

    def test_top_table_renames_and_sorts(self) -> None:
        table = top_table(self.frame, "artist_name", limit=1)
        self.assertEqual(list(table.columns), ["Artist", "Minutes", "Share %"])
        self.assertEqual(table.iloc[0]["Artist"], "Artist One")
        self.assertAlmostEqual(float(table.iloc[0]["Minutes"]), 5.0)

    def test_top_track_table(self) -> None:
        table = top_table(self.frame, "track_name")
        self.assertEqual(list(table.columns), ["Track", "Minutes", "Share %"])
        self.assertEqual(len(table), 3)

    def test_top_table_empty(self) -> None:
        empty = prepare_frame(pd.DataFrame(), "UTC")
        self.assertTrue(top_table(empty, "artist_name").empty)

    def test_monthly_table(self) -> None:
        table = monthly_table(self.frame)
        self.assertEqual(list(table.columns), ["Month", "Minutes", "Streams", "Tracks", "Artists"])
        self.assertEqual(len(table), 1)
        self.assertEqual(int(table.iloc[0]["Streams"]), 3)

    def test_monthly_table_empty(self) -> None:
        empty = prepare_frame(pd.DataFrame(), "UTC")
        self.assertTrue(monthly_table(empty).empty)

    def test_hourly_table(self) -> None:
        table = hourly_table(self.frame)
        self.assertEqual(list(table.columns), ["Hour", "Minutes", "Streams"])
        self.assertEqual(int(table["Streams"].sum()), 3)

    def test_daily_table(self) -> None:
        table = daily_table(self.frame)
        self.assertEqual(list(table.columns), ["Day", "Minutes"])
        # 23:30Z and 10:00Z the next day both land on 2 Jan in Kolkata.
        self.assertEqual(len(table), 2)
        self.assertTrue(pd.api.types.is_datetime64_any_dtype(table["Day"]))

    def test_daily_table_empty(self) -> None:
        empty = prepare_frame(pd.DataFrame(), "UTC")
        self.assertTrue(daily_table(empty).empty)


if __name__ == "__main__":
    unittest.main()
