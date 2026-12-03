"""Tests for the local dashboard's activity-pattern helpers."""

from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

from spotify_history.analytics import (
    DENSITY_DIMENSIONS,
    activity_density,
    daily_activity,
    day_calendar_heatmap,
    day_of_month_average,
    hour_month_heatmap,
    hour_of_day_average,
    hour_weekday_heatmap,
    month_of_year_average,
    monthly_activity,
    weekday_average,
    weekday_month_heatmap,
    weekly_activity,
    yearly_activity,
)


class ActivityPatternTests(unittest.TestCase):
    def sample_frame(self) -> pd.DataFrame:
        rows = [
            ("2024-01-01T10:00:00Z", "One", 60),
            ("2024-01-01T11:00:00Z", "One", 30),
            ("2024-01-08T10:00:00Z", "Two", 60),
            ("2024-02-05T10:00:00Z", "Three", 30),
            ("2024-02-14T15:00:00Z", "Four", 120),
            ("2025-01-02T10:00:00Z", "Five", 60),
        ]
        frame = pd.DataFrame(rows, columns=["played_at", "track_name", "ms_played"])
        frame["played_dt"] = pd.to_datetime(frame["played_at"], utc=True)
        frame["local_dt"] = frame["played_dt"]
        frame["_minutes"] = frame["ms_played"]
        return frame

    def test_averages_normalise_by_observed_periods(self) -> None:
        hours = hour_of_day_average(self.sample_frame())
        ten = hours.loc[hours["Hour"] == 10].iloc[0]
        self.assertEqual(ten["Minutes"], 210)
        self.assertAlmostEqual(ten["Avg minutes"], 42.0)
        self.assertEqual(ten["Active days"], 4)

        weekdays = weekday_average(self.sample_frame())
        monday = weekdays.loc[weekdays["Day"] == 0].iloc[0]
        self.assertEqual(monday["Day name"], "Monday")
        self.assertAlmostEqual(monday["Avg minutes"], 36.0)
        self.assertEqual(monday["Active weeks"], 3)

        dates = day_of_month_average(self.sample_frame())
        first = dates.loc[dates["Day"] == 1].iloc[0]
        self.assertAlmostEqual(first["Avg minutes"], 30.0)
        self.assertEqual(first["Active months"], 1)

        months = month_of_year_average(self.sample_frame())
        january = months.loc[months["Month"] == 1].iloc[0]
        self.assertEqual(january["Month name"], "January")
        self.assertAlmostEqual(january["Avg minutes"], 105.0)
        self.assertEqual(january["Active years"], 2)

    def test_average_tables_cover_every_bucket(self) -> None:
        frame = self.sample_frame()
        self.assertEqual(len(hour_of_day_average(frame)), 24)
        self.assertEqual(len(weekday_average(frame)), 7)
        self.assertEqual(len(day_of_month_average(frame)), 31)
        self.assertEqual(len(month_of_year_average(frame)), 12)

    def test_period_activity_tables(self) -> None:
        frame = self.sample_frame()
        daily = daily_activity(frame)
        weekly = weekly_activity(frame)
        monthly = monthly_activity(frame)
        yearly = yearly_activity(frame)
        self.assertEqual([len(daily), len(weekly), len(monthly), len(yearly)], [5, 5, 3, 2])
        for table in (daily, weekly, monthly, yearly):
            self.assertAlmostEqual(float(table["Minutes"].sum()), 360.0)
        self.assertEqual(yearly.iloc[0]["Active months"], 2)

    def test_heatmaps_cover_the_full_calendar(self) -> None:
        frame = self.sample_frame()
        calendar = day_calendar_heatmap(frame)
        self.assertEqual(len(calendar), 91)  # Jan + leap Feb + Jan
        self.assertEqual(int((calendar["Minutes"] == 0).sum()), 86)
        self.assertAlmostEqual(float(calendar["Minutes"].sum()), 360.0)
        for table in (
            hour_weekday_heatmap(frame),
            hour_month_heatmap(frame),
            weekday_month_heatmap(frame),
        ):
            self.assertAlmostEqual(float(table["Minutes"].sum()), 360.0)

    def test_density_integrates_to_total_minutes(self) -> None:
        frame = self.sample_frame()
        curve = activity_density(frame, "Hour of day", points=481)
        self.assertEqual(list(curve.columns), ["Value", "Density", "Split", "Split order"])
        self.assertEqual(set(curve["Split"]), {"All"})
        self.assertEqual(len(curve), 481)
        self.assertTrue((curve["Density"] >= 0).all())
        area = np.trapezoid(curve["Density"].to_numpy(), curve["Value"].to_numpy())
        self.assertAlmostEqual(float(area), float(frame["_minutes"].sum()), delta=1.5)

    def test_density_dimensions_cover_their_buckets(self) -> None:
        frame = self.sample_frame()
        expected_points = {
            "Hour of day": (24, 201),
            "Day of week": (7, 201),
            "Day of month": (31, 201),
            "Month of year": (12, 201),
            "Week of year": (53, 201),
        }
        for dimension, (buckets, points) in expected_points.items():
            spec = DENSITY_DIMENSIONS[dimension]
            self.assertEqual(len(spec["labels"]), buckets)
            lo, hi = spec["bounds"]
            curve = activity_density(frame, dimension, points=points)
            self.assertAlmostEqual(float(curve["Value"].min()), float(lo))
            self.assertAlmostEqual(float(curve["Value"].max()), float(hi))
            self.assertEqual(len(curve), points)

    def test_density_splits_keep_one_curve_per_label(self) -> None:
        frame = self.sample_frame()
        weekday = activity_density(frame, "Hour of day", "Weekday")
        self.assertEqual(
            set(weekday["Split"]), {"Monday", "Wednesday", "Thursday"}
        )
        self.assertEqual(weekday.groupby("Split")["Value"].size().unique().tolist(), [201])

        month = activity_density(frame, "Day of week", "Month")
        self.assertEqual(set(month["Split"]), {"January", "February"})

        year = activity_density(frame, "Month of year", "Year")
        self.assertEqual(set(year["Split"]), {"2024", "2025"})
        self.assertEqual(set(year["Split order"]), {0, 1})

        for curve in (weekday, month, year):
            for _, group in curve.groupby("Split"):
                area = np.trapezoid(group["Density"].to_numpy(), group["Value"].to_numpy())
                self.assertGreaterEqual(float(area), 0)

    def test_density_wraps_circular_dimensions_only(self) -> None:
        late = self.sample_frame().iloc[[4]].copy()
        late["local_dt"] = pd.Timestamp("2024-02-14 23:00:00", tz="UTC")

        # A single play at 23:00 should bleed across midnight onto hour 0.
        hourly = activity_density(late, "Hour of day")
        near_midnight = float(
            hourly.loc[(hourly["Value"] - (-0.5)).abs().idxmin(), "Density"]
        )
        midday = float(hourly.loc[(hourly["Value"] - 11.5).abs().idxmin(), "Density"])
        self.assertGreater(near_midnight, midday)

        # Day of month does not wrap, so a play on the 1st should not reach the 31st.
        first_day = late.copy()
        first_day["local_dt"] = pd.Timestamp("2024-02-01 23:00:00", tz="UTC")
        daily = activity_density(first_day, "Day of month")
        near_first = float(daily.loc[(daily["Value"] - 1.0).abs().idxmin(), "Density"])
        near_last = float(daily.loc[(daily["Value"] - 31.0).abs().idxmin(), "Density"])
        self.assertGreater(near_first, near_last)

    def test_density_rejects_unknown_options(self) -> None:
        frame = self.sample_frame()
        with self.assertRaises(ValueError):
            activity_density(frame, "Fortnight")
        with self.assertRaises(ValueError):
            activity_density(frame, "Hour of day", "Decade")

        curve = activity_density(pd.DataFrame(), "Hour of day")
        self.assertTrue(curve.empty)
        self.assertEqual(
            list(curve.columns), ["Value", "Density", "Split", "Split order"]
        )

    def test_empty_frames_return_typed_columns(self) -> None:
        empty = pd.DataFrame()
        for helper in (
            hour_of_day_average,
            weekday_average,
            day_of_month_average,
            month_of_year_average,
            daily_activity,
            weekly_activity,
            monthly_activity,
            yearly_activity,
            day_calendar_heatmap,
            hour_weekday_heatmap,
            hour_month_heatmap,
            weekday_month_heatmap,
        ):
            table = helper(empty)
            self.assertTrue(table.empty)
            self.assertIn("Minutes", table.columns)


if __name__ == "__main__":
    unittest.main()
