"""Pure pandas helpers for the dashboard's Wrapped-style visuals."""

from __future__ import annotations

import calendar
from datetime import timedelta

import numpy as np
import pandas as pd

MONTH_FORMAT = "%Y-%m-01"
DAY_FORMAT = "%Y-%m-%d"
WEEKDAY_NAMES = (
    "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday",
)
MONTH_NAMES = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)


def _month_column(frame: pd.DataFrame) -> pd.Series:
    """Bucket local timestamps into month-start dates."""
    return pd.to_datetime(frame["local_dt"].dt.strftime(MONTH_FORMAT))


def _day_series(frame: pd.DataFrame) -> pd.Series:
    """Local dates as naive datetimes, whether or not the dashboard added day_date."""
    if "day_date" in frame.columns:
        return pd.to_datetime(frame["day_date"], errors="coerce")
    return pd.to_datetime(frame["local_dt"].dt.strftime("%Y-%m-%d"), errors="coerce")


def _hour_series(frame: pd.DataFrame) -> pd.Series:
    return frame["hour"] if "hour" in frame.columns else frame["local_dt"].dt.hour


def share_table(
    frame: pd.DataFrame, key: str, *, limit: int = 8
) -> pd.DataFrame:
    """Top entities by minutes plus an 'Other' slice, with percentage shares."""
    columns = [key, "Minutes", "Share %"]
    if frame.empty:
        return pd.DataFrame(columns=columns)
    totals = (
        frame.groupby(key, dropna=True)["_minutes"]
        .sum()
        .sort_values(ascending=False)
    )
    if totals.empty or totals.sum() <= 0:
        return pd.DataFrame(columns=columns)

    table = totals.head(limit).rename_axis(key).reset_index(name="Minutes")
    remainder = float(totals.iloc[limit:].sum())
    if remainder > 0:
        table.loc[len(table)] = {key: "Other", "Minutes": remainder}
    total = float(totals.sum())
    table["Share %"] = (table["Minutes"] / total * 100).round(1)
    return table[columns]


def monthly_summary(frame: pd.DataFrame) -> pd.DataFrame:
    """Streams, minutes, unique tracks and artists per month."""
    if frame.empty:
        return pd.DataFrame(columns=["Month", "Minutes", "Streams", "Tracks", "Artists"])
    work = frame.assign(Month=_month_column(frame))
    return (
        work.groupby("Month", observed=True)
        .agg(
            Minutes=("_minutes", "sum"),
            Streams=("_minutes", "size"),
            Tracks=("track_uri", "nunique"),
            Artists=("artist_name", "nunique"),
        )
        .reset_index()
        .sort_values("Month")
    )


def top_artist_months(frame: pd.DataFrame, limit: int = 6) -> pd.DataFrame:
    """Monthly minutes for the most-played artists in the selected range."""
    columns = ["Month", "Artist", "Minutes"]
    if frame.empty:
        return pd.DataFrame(columns=columns)
    top_names = frame.groupby("artist_name")["_minutes"].sum().nlargest(limit).index
    work = frame[frame["artist_name"].isin(top_names)].assign(Month=_month_column(frame))
    return (
        work.groupby(["Month", "artist_name"], observed=True)
        .agg(Minutes=("_minutes", "sum"))
        .reset_index()
        .rename(columns={"artist_name": "Artist"})
        .sort_values(["Month", "Minutes"], ascending=[True, False])
    )


def discovery_split(frame: pd.DataFrame) -> pd.DataFrame:
    """Monthly split of plays from tracks first heard in the range vs repeats."""
    if frame.empty:
        return pd.DataFrame(columns=["Month", "Kind", "Streams"])
    work = frame.sort_values("played_dt").assign(Month=_month_column(frame))
    first_seen = work.groupby("track_uri")["played_dt"].transform("min")
    work["Kind"] = "Repeat play"
    new_tracks = work["played_dt"].eq(first_seen) & work["track_uri"].notna()
    work.loc[new_tracks, "Kind"] = "New track"
    return (
        work.groupby(["Month", "Kind"], observed=True)
        .size()
        .reset_index(name="Streams")
        .sort_values("Month")
    )


def calendar_heatmap(frame: pd.DataFrame) -> pd.DataFrame:
    """One row per week/day cell for a GitHub-style listening calendar."""
    if frame.empty:
        return pd.DataFrame(columns=["Week", "Day", "Minutes"])
    work = frame.copy()
    work["Week"] = work["local_dt"].dt.normalize() - pd.to_timedelta(
        work["local_dt"].dt.weekday, unit="D"
    )
    work["Day"] = work["local_dt"].dt.day_name()
    return (
        work.groupby(["Week", "Day"], observed=True)
        .agg(Minutes=("_minutes", "sum"))
        .reset_index()
    )


def _week_start(frame: pd.DataFrame) -> pd.Series:
    """Monday-start week keys for each local timestamp."""
    local = frame["local_dt"]
    return local.dt.normalize() - pd.to_timedelta(local.dt.weekday, unit="D")


def _bucket_averages(
    frame: pd.DataFrame,
    bucket: pd.Series,
    period: pd.Series,
    values: list[int],
    label: str,
    period_label: str,
) -> pd.DataFrame:
    """Average activity per bucket, normalised by the periods present in the range.

    ``bucket`` is what the user compares (hour, weekday, date, or month). ``period``
    is the unit that gets one vote in the average (day, week, month, or year), so a
    busy day does not make one hour look more typical than the others.
    """
    active = f"Active {period_label}"
    columns = [
        label, "Minutes", "Streams", "Avg minutes", "Avg streams", active,
    ]
    if frame.empty:
        return pd.DataFrame(columns=columns)

    work = pd.DataFrame(
        {
            "_bucket": bucket.to_numpy(),
            "_period": period.to_numpy(),
            "_minutes": frame["_minutes"].to_numpy(),
        }
    )
    grouped = (
        work.groupby("_bucket", observed=True)
        .agg(
            Minutes=("_minutes", "sum"),
            Streams=("_bucket", "size"),
            **{active: ("_period", "nunique")},
        )
        .reindex(values, fill_value=0)
        .fillna(0)
    )
    divisor = max(1, int(period.nunique()))
    grouped["Avg minutes"] = grouped["Minutes"] / divisor
    grouped["Avg streams"] = grouped["Streams"] / divisor
    return grouped.reset_index(names=label)[columns].sort_values(label)


def hour_of_day_average(frame: pd.DataFrame) -> pd.DataFrame:
    """Average minutes and streams for each local hour (0–23), per active day."""
    columns = ["Hour", "Minutes", "Streams", "Avg minutes", "Avg streams", "Active days"]
    if frame.empty:
        return pd.DataFrame(columns=columns)
    periods = _day_series(frame).dt.strftime(DAY_FORMAT)
    return _bucket_averages(
        frame, _hour_series(frame), periods, list(range(24)), "Hour", "days",
    )


def weekday_average(frame: pd.DataFrame) -> pd.DataFrame:
    """Average activity per weekday (0=Monday), normalised by weeks in range."""
    columns = [
        "Day", "Day name", "Minutes", "Streams", "Avg minutes", "Avg streams",
        "Active weeks",
    ]
    if frame.empty:
        return pd.DataFrame(columns=columns)
    periods = _week_start(frame).dt.strftime(DAY_FORMAT)
    table = _bucket_averages(
        frame,
        frame["local_dt"].dt.weekday,
        periods,
        list(range(7)),
        "Day",
        "weeks",
    )
    table["Day name"] = table["Day"].map(lambda value: WEEKDAY_NAMES[int(value)])
    return table[columns]


def day_of_month_average(frame: pd.DataFrame) -> pd.DataFrame:
    """Average activity on each date (1–31), normalised by months in range."""
    columns = ["Day", "Minutes", "Streams", "Avg minutes", "Avg streams", "Active months"]
    if frame.empty:
        return pd.DataFrame(columns=columns)
    periods = _month_column(frame).dt.strftime(MONTH_FORMAT)
    return _bucket_averages(
        frame, frame["local_dt"].dt.day, periods, list(range(1, 32)), "Day", "months",
    )


def month_of_year_average(frame: pd.DataFrame) -> pd.DataFrame:
    """Average activity in each calendar month, normalised by years in range."""
    columns = [
        "Month", "Month name", "Minutes", "Streams", "Avg minutes", "Avg streams",
        "Active years",
    ]
    if frame.empty:
        return pd.DataFrame(columns=columns)
    periods = frame["local_dt"].dt.year
    table = _bucket_averages(
        frame,
        frame["local_dt"].dt.month,
        periods,
        list(range(1, 13)),
        "Month",
        "years",
    )
    table["Month name"] = table["Month"].map(lambda value: MONTH_NAMES[int(value) - 1])
    return table[columns]


DENSITY_DIMENSIONS: dict[str, dict[str, object]] = {
    "Hour of day": {
        "title": "Hour of day",
        "values": lambda frame: frame["local_dt"].dt.hour,
        "bounds": (-0.5, 23.5),
        "bandwidth": 1.0,
        "circular": True,
        "labels": [f"{hour:02d}" for hour in range(24)],
    },
    "Day of week": {
        "title": "Day of week",
        "values": lambda frame: frame["local_dt"].dt.weekday,
        "bounds": (-0.5, 6.5),
        "bandwidth": 0.6,
        "circular": True,
        "labels": list(WEEKDAY_NAMES),
    },
    "Day of month": {
        "title": "Day of month",
        "values": lambda frame: frame["local_dt"].dt.day,
        "bounds": (0.5, 31.5),
        "bandwidth": 1.0,
        "circular": False,
        "labels": [str(day) for day in range(1, 32)],
    },
    "Month of year": {
        "title": "Month of year",
        "values": lambda frame: frame["local_dt"].dt.month,
        "bounds": (0.5, 12.5),
        "bandwidth": 0.7,
        "circular": True,
        "labels": [name[:3] for name in MONTH_NAMES],
    },
    "Week of year": {
        "title": "Week of year",
        "values": lambda frame: frame["local_dt"].dt.isocalendar().week.astype(int),
        "bounds": (0.5, 53.5),
        "bandwidth": 1.5,
        "circular": True,
        "labels": [f"W{week}" for week in range(1, 54)],
    },
}


def _density_curve(
    values: pd.Series,
    weights: pd.Series,
    spec: dict[str, object],
    points: int,
) -> pd.DataFrame:
    """Weighted Gaussian KDE curve over one integer-bucket dimension."""
    lo, hi = spec["bounds"]  # type: ignore[misc]
    bandwidth = float(spec["bandwidth"])
    span = float(hi) - float(lo)
    bins = int(round(span))
    index = np.floor(values.to_numpy(dtype=float) - float(lo)).astype(int)
    index = np.clip(index, 0, bins - 1)
    histogram = np.bincount(
        index, weights=weights.to_numpy(dtype=float), minlength=bins
    ).astype(float)
    centers = float(lo) + np.arange(bins) + 0.5
    if spec["circular"]:
        histogram = np.tile(histogram, 3)
        centers = np.concatenate([centers - span, centers, centers + span])
    grid = np.linspace(float(lo), float(hi), points)
    kernel = np.exp(-0.5 * ((grid[:, None] - centers[None, :]) / bandwidth) ** 2)
    density = kernel @ histogram / (bandwidth * np.sqrt(2 * np.pi))
    return pd.DataFrame({"Value": grid, "Density": density})


def activity_density(
    frame: pd.DataFrame,
    dimension: str,
    split_by: str | None = None,
    *,
    points: int = 201,
) -> pd.DataFrame:
    """Smooth weighted density for a time dimension, optionally split by another.

    ``dimension`` is a key from :data:`DENSITY_DIMENSIONS`; ``split_by`` is
    ``None``, ``"Weekday"``, ``"Month"``, or ``"Year"``. Densities use listening
    minutes as weights, so the curve keeps the same scale as the rest of the tab.
    """
    columns = ["Value", "Density", "Split", "Split order"]
    if frame.empty:
        return pd.DataFrame(columns=columns)
    if dimension not in DENSITY_DIMENSIONS:
        raise ValueError(f"Unknown density dimension: {dimension}")

    spec = DENSITY_DIMENSIONS[dimension]
    values = pd.to_numeric(spec["values"](frame), errors="coerce")  # type: ignore[operator]
    weights = pd.to_numeric(frame["_minutes"], errors="coerce").fillna(0)

    if split_by is None:
        labels = pd.Series("All", index=frame.index)
        order = ["All"]
    elif split_by == "Weekday":
        raw = frame["local_dt"].dt.weekday
        labels = raw.map(
            lambda value: WEEKDAY_NAMES[int(value)] if pd.notna(value) else None
        )
        order = list(WEEKDAY_NAMES)
    elif split_by == "Month":
        raw = frame["local_dt"].dt.month
        labels = raw.map(
            lambda value: MONTH_NAMES[int(value) - 1] if pd.notna(value) else None
        )
        order = list(MONTH_NAMES)
    elif split_by == "Year":
        raw = frame["local_dt"].dt.year
        labels = raw.map(lambda value: str(int(value)) if pd.notna(value) else None)
        order = [str(int(value)) for value in sorted(raw.dropna().unique())]
    else:
        raise ValueError(f"Unknown density split: {split_by}")

    order_map = {label: position for position, label in enumerate(order)}
    frames = []
    for label in order:
        mask = values.notna() & labels.eq(label)
        if not mask.any():
            continue
        curve = _density_curve(values[mask], weights[mask], spec, points)
        curve["Split"] = label
        curve["Split order"] = order_map[label]
        frames.append(curve)
    if not frames:
        return pd.DataFrame(columns=columns)
    return pd.concat(frames, ignore_index=True)[columns]


def daily_activity(frame: pd.DataFrame) -> pd.DataFrame:
    """Minutes, streams, and active hours for every day with plays."""
    columns = ["Day", "Minutes", "Streams", "Active hours"]
    if frame.empty:
        return pd.DataFrame(columns=columns)
    work = frame.assign(Day=_day_series(frame), _hour=_hour_series(frame))
    return (
        work.groupby("Day", observed=True)
        .agg(
            Minutes=("_minutes", "sum"),
            Streams=("_minutes", "size"),
            **{"Active hours": ("_hour", "nunique")},
        )
        .reset_index()
        .sort_values("Day")
    )


def weekly_activity(frame: pd.DataFrame) -> pd.DataFrame:
    """Minutes, streams, and active days for every Monday-start week with plays."""
    columns = ["Week", "Minutes", "Streams", "Active days"]
    if frame.empty:
        return pd.DataFrame(columns=columns)
    work = frame.assign(Week=_week_start(frame), _day=_day_series(frame))
    return (
        work.groupby("Week", observed=True)
        .agg(
            Minutes=("_minutes", "sum"),
            Streams=("_minutes", "size"),
            **{"Active days": ("_day", "nunique")},
        )
        .reset_index()
        .sort_values("Week")
    )


def monthly_activity(frame: pd.DataFrame) -> pd.DataFrame:
    """Minutes, streams, and active days for every month with plays."""
    columns = ["Month", "Minutes", "Streams", "Active days"]
    if frame.empty:
        return pd.DataFrame(columns=columns)
    work = frame.assign(Month=_month_column(frame))
    days = _day_series(frame)
    work["_day"] = days
    return (
        work.groupby("Month", observed=True)
        .agg(
            Minutes=("_minutes", "sum"),
            Streams=("_minutes", "size"),
            **{"Active days": ("_day", "nunique")},
        )
        .reset_index()
        .sort_values("Month")
    )


def yearly_activity(frame: pd.DataFrame) -> pd.DataFrame:
    """Minutes, streams, and active days/months for every year with plays."""
    columns = ["Year", "Minutes", "Streams", "Active days", "Active months"]
    if frame.empty:
        return pd.DataFrame(columns=columns)
    work = frame.assign(Year=frame["local_dt"].dt.year)
    days = _day_series(frame)
    months = _month_column(frame)
    work["_day"] = days
    work["_month"] = months
    return (
        work.groupby("Year", observed=True)
        .agg(
            Minutes=("_minutes", "sum"),
            Streams=("_minutes", "size"),
            **{"Active days": ("_day", "nunique"), "Active months": ("_month", "nunique")},
        )
        .reset_index()
        .sort_values("Year")
    )


def day_calendar_heatmap(frame: pd.DataFrame) -> pd.DataFrame:
    """Every calendar day in the months present, including zero-activity days."""
    columns = ["Month", "Day", "Minutes", "Streams"]
    if frame.empty:
        return pd.DataFrame(columns=columns)
    work = frame.assign(Month=_month_column(frame), Day=frame["local_dt"].dt.day)
    totals = (
        work.groupby(["Month", "Day"], observed=True)
        .agg(Minutes=("_minutes", "sum"), Streams=("_minutes", "size"))
    )
    full_index = []
    for month in totals.index.get_level_values("Month").unique():
        stamp = pd.Timestamp(month)
        days_in_month = calendar.monthrange(stamp.year, stamp.month)[1]
        for day in range(1, days_in_month + 1):
            full_index.append((stamp, day))
    index = pd.MultiIndex.from_tuples(full_index, names=["Month", "Day"])
    return totals.reindex(index, fill_value=0).reset_index()[columns]


def hour_weekday_heatmap(frame: pd.DataFrame) -> pd.DataFrame:
    """Minutes and streams for each weekday × hour cell (0=Monday)."""
    columns = ["Day", "Hour", "Minutes", "Streams"]
    if frame.empty:
        return pd.DataFrame(columns=columns)
    work = frame.assign(Day=frame["local_dt"].dt.weekday, Hour=_hour_series(frame))
    return (
        work.groupby(["Day", "Hour"], observed=True)
        .agg(Minutes=("_minutes", "sum"), Streams=("_minutes", "size"))
        .reset_index()[columns]
    )


def hour_month_heatmap(frame: pd.DataFrame) -> pd.DataFrame:
    """Minutes and streams for each month × hour cell."""
    columns = ["Month", "Hour", "Minutes", "Streams"]
    if frame.empty:
        return pd.DataFrame(columns=columns)
    work = frame.assign(Month=_month_column(frame), Hour=_hour_series(frame))
    return (
        work.groupby(["Month", "Hour"], observed=True)
        .agg(Minutes=("_minutes", "sum"), Streams=("_minutes", "size"))
        .reset_index()[columns]
    )


def weekday_month_heatmap(frame: pd.DataFrame) -> pd.DataFrame:
    """Minutes and streams for each month × weekday cell (0=Monday)."""
    columns = ["Month", "Day", "Minutes", "Streams"]
    if frame.empty:
        return pd.DataFrame(columns=columns)
    work = frame.assign(Month=_month_column(frame), Day=frame["local_dt"].dt.weekday)
    return (
        work.groupby(["Month", "Day"], observed=True)
        .agg(Minutes=("_minutes", "sum"), Streams=("_minutes", "size"))
        .reset_index()[columns]
    )


def listening_sessions(frame: pd.DataFrame, gap_minutes: int = 30) -> pd.DataFrame:
    """Group plays into sessions separated by a gap longer than `gap_minutes`."""
    columns = ["Start", "End", "Minutes", "Streams", "Tracks"]
    if frame.empty:
        return pd.DataFrame(columns=columns)
    ordered = frame.sort_values("played_dt").copy()
    gap = timedelta(minutes=gap_minutes)
    new_session = ordered["played_dt"].diff() > gap
    ordered["Session"] = new_session.cumsum()
    sessions = (
        ordered.groupby("Session", observed=True)
        .agg(
            Start=("played_dt", "min"),
            End=("played_dt", "max"),
            Minutes=("_minutes", "sum"),
            Streams=("_minutes", "size"),
            Tracks=("track_uri", "nunique"),
        )
        .reset_index(drop=True)
    )
    return sessions.sort_values("Minutes", ascending=False).reset_index(drop=True)


def top_song_each_month(frame: pd.DataFrame) -> pd.DataFrame:
    """The most-listened track for each month in the selected range."""
    columns = ["Month", "Track", "Artist", "Album", "Minutes"]
    if frame.empty:
        return pd.DataFrame(columns=columns)
    work = frame.assign(Month=_month_column(frame))
    table = (
        work.groupby(["Month", "track_name", "artist_name"], dropna=True)["_minutes"]
        .sum()
        .reset_index(name="Minutes")
    )
    if table.empty:
        return pd.DataFrame(columns=columns)
    album = work.groupby(["Month", "track_name"], dropna=True)["album_name"].first()
    table["Album"] = [
        album.get((row.Month, row.track_name)) for row in table.itertuples(index=False)
    ]
    best = table.loc[table.groupby("Month")["Minutes"].idxmax()]
    return (
        best.rename(columns={"track_name": "Track", "artist_name": "Artist"})
        .sort_values("Month")[columns]
        .reset_index(drop=True)
    )


def _library_key(frame: pd.DataFrame, kind: str) -> pd.Series:
    """Stable grouping key for the full-history library tables."""
    if kind == "artist":
        return frame["artist_name"].fillna("Unknown artist").astype(str)
    if kind == "album":
        artist = frame["artist_name"].fillna("Unknown artist").astype(str)
        album = frame["album_name"].fillna("Unknown album").astype(str)
        return artist + " — " + album
    uri = frame["track_uri"].fillna("").astype(str)
    fallback = (
        frame["track_name"].fillna("Unknown track").astype(str)
        + " — "
        + frame["artist_name"].fillna("Unknown artist").astype(str)
    )
    return uri.where(uri.ne(""), fallback)


def _stamp(value: object) -> str:
    """Sortable local timestamp string for library tables."""
    if pd.isna(value):
        return ""
    stamp = pd.Timestamp(value)
    try:
        return stamp.tz_localize(None).strftime("%Y-%m-%d %H:%M")
    except TypeError:
        return stamp.strftime("%Y-%m-%d %H:%M")


def _finish_library(table: pd.DataFrame, total_minutes: float) -> pd.DataFrame:
    """Add shares/ranks and format discovery dates for display."""
    if table.empty:
        return table
    first = table["_first"]
    last = table["_last"]
    table["Share %"] = (
        table["Minutes"] / total_minutes * 100 if total_minutes > 0 else 0.0
    ).round(1)
    table["Avg play"] = (table["Minutes"] / table["Plays"].replace(0, float("nan"))).round(2)
    table["Play rank"] = table["Plays"].rank(method="dense", ascending=False).astype("Int64")
    table["Minute rank"] = table["Minutes"].rank(method="dense", ascending=False).astype("Int64")
    table["Discovery rank"] = first.rank(
        method="dense", ascending=True, na_option="bottom"
    ).astype("Int64")
    table["First heard"] = first.map(_stamp)
    table["Last heard"] = last.map(_stamp)
    return table.drop(columns=["_first", "_last"])


def track_library(frame: pd.DataFrame, *, full_play_ms: int = 30_000) -> pd.DataFrame:
    """Every track in the range with plays, time, discovery dates and ranks."""
    columns = [
        "Track", "Artist", "Album", "Plays", "Minutes", "Share %", "Avg play",
        "Full plays", "Quick skips", "Days heard", "Months heard",
        "First heard", "Last heard", "Play rank", "Minute rank", "Discovery rank",
    ]
    if frame.empty:
        return pd.DataFrame(columns=columns)

    work = frame.copy()
    work["_key"] = _library_key(work, "track")
    work["_day"] = _day_series(work).dt.strftime("%Y-%m-%d")
    work["_month"] = _month_column(work)
    work["_full"] = pd.to_numeric(work["ms_played"], errors="coerce").fillna(0) >= full_play_ms

    table = (
        work.groupby("_key", dropna=False)
        .agg(
            Track=("track_name", "first"),
            Artist=("artist_name", "first"),
            Album=("album_name", "first"),
            Plays=("track_uri", "size"),
            Minutes=("_minutes", "sum"),
            **{"Full plays": ("_full", "sum")},
            **{"Days heard": ("_day", "nunique")},
            **{"Months heard": ("_month", "nunique")},
            _first=("local_dt", "min"),
            _last=("local_dt", "max"),
        )
        .reset_index(drop=True)
    )
    table["Quick skips"] = table["Plays"] - table["Full plays"]
    total = float(work["_minutes"].sum())
    table = _finish_library(table, total)
    table["Minutes"] = table["Minutes"].round(1)
    return table.sort_values("First heard").reset_index(drop=True)[columns]


def artist_library(
    frame: pd.DataFrame, genres: dict[str, list[str]] | None = None
) -> pd.DataFrame:
    """Every artist in the range with library metrics and cached genres."""
    columns = [
        "Artist", "Genres", "Top track", "Top album", "Tracks", "Albums",
        "Plays", "Minutes", "Share %", "Avg play", "Days heard", "Months heard",
        "First heard", "Last heard", "Play rank", "Minute rank", "Discovery rank",
    ]
    if frame.empty:
        return pd.DataFrame(columns=columns)

    work = frame.copy()
    work["_key"] = _library_key(work, "artist")
    work["_day"] = _day_series(work).dt.strftime("%Y-%m-%d")
    work["_month"] = _month_column(work)

    table = (
        work.groupby("_key", dropna=False)
        .agg(
            Artist=("artist_name", "first"),
            Tracks=("track_uri", "nunique"),
            Albums=("album_name", "nunique"),
            Plays=("track_uri", "size"),
            Minutes=("_minutes", "sum"),
            **{"Days heard": ("_day", "nunique")},
            **{"Months heard": ("_month", "nunique")},
            _first=("local_dt", "min"),
            _last=("local_dt", "max"),
        )
        .reset_index()
    )

    def best(column: str, label: str) -> pd.Series:
        totals = (
            work.groupby(["_key", column], dropna=True)["_minutes"]
            .sum()
            .reset_index(name="Minutes")
        )
        if totals.empty:
            return pd.Series(dtype=object)
        winner = totals.loc[totals.groupby("_key")["Minutes"].idxmax()]
        return winner.set_index("_key")[column].rename(label)

    table = table.join(best("track_name", "Top track"), on="_key")
    table = table.join(best("album_name", "Top album"), on="_key")

    lookup = normalize_genre_map(genres or {})
    table["Genres"] = table["Artist"].map(
        lambda name: ", ".join(sorted(lookup.get(str(name).casefold(), []), key=str.casefold))
        or "Unknown"
    )
    table = _finish_library(table, float(work["_minutes"].sum()))
    table["Minutes"] = table["Minutes"].round(1)
    return table.sort_values("First heard").reset_index(drop=True)[columns]


def album_library(frame: pd.DataFrame) -> pd.DataFrame:
    """Every artist + album in the range, with whole-album listening metrics."""
    columns = [
        "Album", "Artist", "Tracks", "Plays", "Minutes", "Share %", "Avg play",
        "Top song", "Top song %", "Days heard", "Months heard",
        "First heard", "Last heard", "Play rank", "Minute rank", "Discovery rank",
    ]
    if frame.empty:
        return pd.DataFrame(columns=columns)

    work = frame.copy()
    work["_key"] = _library_key(work, "album")
    work["_day"] = _day_series(work).dt.strftime("%Y-%m-%d")
    work["_month"] = _month_column(work)

    table = (
        work.groupby("_key", dropna=False)
        .agg(
            Album=("album_name", "first"),
            Artist=("artist_name", "first"),
            Tracks=("track_uri", "nunique"),
            Plays=("track_uri", "size"),
            Minutes=("_minutes", "sum"),
            **{"Days heard": ("_day", "nunique")},
            **{"Months heard": ("_month", "nunique")},
            _first=("local_dt", "min"),
            _last=("local_dt", "max"),
        )
        .reset_index()
    )

    song_totals = (
        work.groupby(["_key", "track_name"], dropna=True)["_minutes"]
        .sum()
        .reset_index(name="Minutes")
    )
    if song_totals.empty:
        table["Top song"] = ""
        table["Top song %"] = 0.0
    else:
        winners = song_totals.loc[song_totals.groupby("_key")["Minutes"].idxmax()]
        table["Top song"] = table["_key"].map(winners.set_index("_key")["track_name"])
        album_minutes = table.set_index("_key")["Minutes"]
        shares = winners.set_index("_key")["Minutes"] / album_minutes.reindex(
            winners.set_index("_key").index
        ).replace(0, float("nan"))
        table["Top song %"] = (
            table["_key"].map(shares.fillna(0)) * 100
        ).round(1)

    table = _finish_library(table, float(work["_minutes"].sum()))
    table["Minutes"] = table["Minutes"].round(1)
    return table.sort_values("First heard").reset_index(drop=True)[columns]


def library_search_mask(
    table: pd.DataFrame, columns: list[str], term: str
) -> pd.Series:
    """Case-insensitive search mask for a library table."""
    needle = str(term).strip().casefold()
    if not needle or table.empty or not columns:
        return pd.Series(True, index=table.index)
    return (
        table[columns]
        .astype(str)
        .apply(
            lambda column: column.str.casefold().str.contains(needle, regex=False)
        )
        .any(axis=1)
    )


def library_suggestions(
    table: pd.DataFrame, columns: list[str], term: str, *, limit: int = 12
) -> list[str]:
    """Unique matching names, ranked by exact/prefix match then shortness."""
    needle = str(term).strip().casefold()
    if not needle or table.empty or not columns:
        return []
    matched = table.loc[library_search_mask(table, columns, term)]
    candidates: dict[str, tuple[tuple[int, int, int, str], str]] = {}
    for priority, column in enumerate(columns):
        for value in matched[column].dropna().astype(str):
            key = value.casefold()
            if not key or key in candidates:
                continue
            exact = 0 if key == needle else 1 if key.startswith(needle) else 2
            candidates[key] = ((exact, len(value), priority, key), value)
    ranked = sorted(candidates.values(), key=lambda item: item[0])
    return [value for _, value in ranked[:limit]]


def normalize_genre_map(genres: dict[str, list[str]]) -> dict[str, list[str]]:
    """Case-insensitive copy of an artist → genres map."""
    result: dict[str, list[str]] = {}
    for artist, values in (genres or {}).items():
        cleaned = [str(genre).strip() for genre in values if str(genre).strip()]
        if cleaned:
            result[str(artist).casefold()] = cleaned
    return result


def genre_rows(
    frame: pd.DataFrame,
    genres: dict[str, list[str]],
    *,
    unknown: str = "Unknown",
) -> pd.DataFrame:
    """Explode streams into genre rows with minutes split across each artist's genres."""
    columns = ["Month", "Genre", "Artist", "_minutes", "Streams"]
    if frame.empty:
        return pd.DataFrame(columns=columns)

    lookup = normalize_genre_map(genres)
    artists = frame["artist_name"].astype("string").fillna("")
    genre_lists = artists.map(lambda name: lookup.get(str(name).casefold()) or [unknown])
    work = frame.assign(Genre=genre_lists, Artist=artists.astype(str))
    work["Weight"] = work["Genre"].map(lambda items: 1.0 / max(1, len(items)))
    work = work.explode("Genre")
    work["_minutes"] = pd.to_numeric(work["_minutes"], errors="coerce").fillna(0) * work["Weight"]
    work["Streams"] = work["Weight"]
    work["Month"] = _month_column(work)
    return work[columns]


def genre_summary(rows: pd.DataFrame) -> pd.DataFrame:
    """Totals per genre; minutes are weighted so the grand total is preserved."""
    columns = ["Genre", "Minutes", "Streams", "Artists"]
    if rows.empty:
        return pd.DataFrame(columns=columns)
    return (
        rows.groupby("Genre", observed=True)
        .agg(
            Minutes=("_minutes", "sum"),
            Streams=("Streams", "sum"),
            Artists=("Artist", "nunique"),
        )
        .reset_index()
        .sort_values("Minutes", ascending=False)
        .reset_index(drop=True)
    )


def genre_share_table(summary: pd.DataFrame, *, limit: int = 8) -> pd.DataFrame:
    """Top genres plus an Other slice, with shares of weighted minutes."""
    columns = ["Genre", "Minutes", "Streams", "Artists", "Share %"]
    if summary.empty:
        return pd.DataFrame(columns=columns)
    total = float(summary["Minutes"].sum())
    if total <= 0:
        return pd.DataFrame(columns=columns)

    table = summary.head(limit).copy()
    remainder = summary.iloc[limit:]
    if not remainder.empty:
        table.loc[len(table)] = {
            "Genre": "Other",
            "Minutes": float(remainder["Minutes"].sum()),
            "Streams": float(remainder["Streams"].sum()),
            "Artists": 0,
        }
    table["Share %"] = (table["Minutes"] / total * 100).round(1)
    return table[columns].reset_index(drop=True)


def genre_monthly(rows: pd.DataFrame, *, limit: int = 8) -> pd.DataFrame:
    """Monthly weighted minutes for the most-listened genres."""
    columns = ["Month", "Genre", "Minutes"]
    if rows.empty:
        return pd.DataFrame(columns=columns)
    top = rows.groupby("Genre", observed=True)["_minutes"].sum().nlargest(limit).index
    work = rows[rows["Genre"].isin(top)]
    return (
        work.groupby(["Month", "Genre"], observed=True)
        .agg(Minutes=("_minutes", "sum"))
        .reset_index()
        .sort_values(["Month", "Minutes"], ascending=[True, False])
    )


def genre_diversity(rows: pd.DataFrame) -> pd.DataFrame:
    """Unique genres per month and genres heard for the first time that month."""
    columns = ["Month", "Genres", "New genres"]
    known = rows[rows["Genre"] != "Unknown"] if "Genre" in rows else rows
    if known.empty:
        return pd.DataFrame(columns=columns)
    first_month = known.groupby("Genre", observed=True)["Month"].min()
    monthly = (
        known.groupby("Month", observed=True)
        .agg(Genres=("Genre", "nunique"), Minutes=("_minutes", "sum"))
        .reset_index()
        .sort_values("Month")
    )
    monthly["New genres"] = [
        int((first_month == month).sum()) for month in monthly["Month"]
    ]
    return monthly[columns]


def artist_genre_heatmap(rows: pd.DataFrame, *, artists: int = 12, genres: int = 8) -> pd.DataFrame:
    """Weighted minutes for top artists × top genres."""
    columns = ["Artist", "Genre", "Minutes"]
    if rows.empty:
        return pd.DataFrame(columns=columns)
    top_artists = rows.groupby("Artist", observed=True)["_minutes"].sum().nlargest(artists).index
    top_genres = rows.groupby("Genre", observed=True)["_minutes"].sum().nlargest(genres).index
    work = rows[rows["Artist"].isin(top_artists) & rows["Genre"].isin(top_genres)]
    return (
        work.groupby(["Artist", "Genre"], observed=True)
        .agg(Minutes=("_minutes", "sum"))
        .reset_index()
    )


def artist_quadrants(
    frame: pd.DataFrame,
    rows: pd.DataFrame | None = None,
    *,
    limit: int = 60,
) -> pd.DataFrame:
    """Artist loyalty map: minutes vs active months, sized by stream count."""
    columns = ["Artist", "Minutes", "Streams", "Tracks", "Months", "Top genre", "First", "Last"]
    if frame.empty:
        return pd.DataFrame(columns=columns)
    work = frame.assign(Month=_month_column(frame))
    table = (
        work.groupby("artist_name", dropna=True)
        .agg(
            Minutes=("_minutes", "sum"),
            Streams=("_minutes", "size"),
            Tracks=("track_uri", "nunique"),
            Months=("Month", "nunique"),
            First=("local_dt", "min"),
            Last=("local_dt", "max"),
        )
        .reset_index()
        .rename(columns={"artist_name": "Artist"})
    )
    if rows is not None and not rows.empty:
        top_genre = (
            rows.sort_values("_minutes", ascending=False)
            .groupby("Artist", observed=True)["Genre"]
            .first()
        )
        table["Top genre"] = table["Artist"].map(top_genre).fillna("Unknown")
    else:
        table["Top genre"] = "Unknown"
    return table.sort_values("Minutes", ascending=False).head(limit)[columns].reset_index(drop=True)


def discovery_curve(frame: pd.DataFrame) -> pd.DataFrame:
    """Cumulative unique tracks and artists heard by month."""
    columns = ["Month", "Tracks", "Artists"]
    if frame.empty:
        return pd.DataFrame(columns=columns)
    ordered = frame.sort_values("played_dt")
    work = ordered.assign(
        NewTrack=(~ordered.duplicated("track_uri")).astype(int),
        NewArtist=(~ordered.duplicated("artist_name")).astype(int),
        Month=_month_column(ordered),
    )
    monthly = (
        work.groupby("Month", observed=True)
        .agg(Tracks=("NewTrack", "sum"), Artists=("NewArtist", "sum"))
        .sort_index()
        .cumsum()
        .reset_index()
    )
    return monthly[columns]


def active_streaks(frame: pd.DataFrame) -> pd.DataFrame:
    """Consecutive active-day streaks, longest first."""
    columns = ["Start", "End", "Days"]
    if frame.empty:
        return pd.DataFrame(columns=columns)
    days = _day_series(frame).dropna().drop_duplicates().sort_values()
    if days.empty:
        return pd.DataFrame(columns=columns)
    groups = days.diff().ne(timedelta(days=1)).cumsum()
    streaks = (
        days.groupby(groups)
        .agg(Start="min", End="max", Days="size")
        .reset_index(drop=True)
        .sort_values("Days", ascending=False)
        .reset_index(drop=True)
    )
    return streaks[columns]


def track_loyalty_bins(frame: pd.DataFrame) -> pd.DataFrame:
    """Distribution of tracks by how often they were played."""
    columns = ["Plays", "Tracks", "Streams"]
    if frame.empty:
        return pd.DataFrame(columns=columns)
    counts = frame.groupby("track_uri", dropna=True).size()
    if counts.empty:
        return pd.DataFrame(columns=columns)
    labels = ["1", "2", "3-5", "6-10", "11-25", "26-50", "51-100", "100+"]
    binned = pd.cut(
        counts,
        bins=[0, 1, 2, 5, 10, 25, 50, 100, float("inf")],
        labels=labels,
        right=True,
        include_lowest=True,
    )
    streams = counts.groupby(binned, observed=False).sum().reindex(labels, fill_value=0)
    table = binned.groupby(binned, observed=False).size().reindex(labels, fill_value=0)
    return pd.DataFrame(
        {
            "Plays": labels,
            "Tracks": [int(value) for value in table],
            "Streams": [int(value) for value in streams],
        }
    )


def listening_dna(frame: pd.DataFrame, sessions: pd.DataFrame | None = None) -> pd.DataFrame:
    """Seven normalized Wrapped-style personality scores."""
    columns = ["Dimension", "Score", "Detail"]
    if frame.empty:
        return pd.DataFrame(columns=columns)
    total_streams = max(1, len(frame))
    total_minutes = max(float(frame["_minutes"].sum()), 1.0)

    ordered = frame.sort_values("played_dt")
    artist_share = float(frame.groupby("artist_name")["_minutes"].sum().max()) / total_minutes
    new_share = float((~ordered.duplicated("track_uri")).sum()) / total_streams
    hours = _hour_series(frame)
    night_share = float(frame.loc[(hours >= 22) | (hours < 5), "_minutes"].sum()) / total_minutes
    weekend_share = float(frame.loc[frame["local_dt"].dt.dayofweek >= 5, "_minutes"].sum()) / total_minutes

    days = _day_series(frame).dropna().drop_duplicates().sort_values()
    span_days = max(1, int((days.max() - days.min()).days) + 1) if not days.empty else 1
    consistency = len(days) / span_days
    variety = frame["artist_name"].nunique() / total_streams * 4

    if sessions is None:
        sessions = listening_sessions(frame)
    best_session = float(sessions["Minutes"].max()) if not sessions.empty else 0.0

    def score(value: float) -> float:
        return round(min(100.0, max(0.0, value * 100)), 1)

    return pd.DataFrame(
        [
            ("Obsession", min(1.0, artist_share * 3), f"{artist_share:.1%} of minutes from one artist"),
            ("Discovery", new_share, f"{new_share:.1%} of plays were first hearings here"),
            ("Variety", min(1.0, variety), f"{frame['artist_name'].nunique():,} artists in {total_streams:,} plays"),
            ("Consistency", consistency, f"{len(days):,} of {span_days:,} days had plays"),
            ("Night owl", night_share, f"{night_share:.1%} of minutes after 22:00 or before 05:00"),
            ("Weekend", weekend_share, f"{weekend_share:.1%} of minutes on Saturday/Sunday"),
            ("Depth", min(1.0, best_session / 240), f"Longest session: {best_session:,.0f} min"),
        ],
        columns=columns,
    ).assign(Score=lambda table: table["Score"].map(score))


def month_fingerprint(frame: pd.DataFrame, rows: pd.DataFrame | None = None) -> pd.DataFrame:
    """One row per month with its top artist, album and (optionally) genre."""
    columns = ["Month", "Minutes", "Streams", "Tracks", "Top artist", "Top album", "Top genre"]
    if frame.empty:
        return pd.DataFrame(columns=columns)
    work = frame.assign(Month=_month_column(frame))
    table = monthly_summary(work)[["Month", "Minutes", "Streams", "Tracks"]]

    def winner(column: str, label: str) -> pd.Series:
        totals = (
            work.groupby(["Month", column], dropna=True)["_minutes"]
            .sum()
            .reset_index(name="Minutes")
        )
        if totals.empty:
            return pd.Series(index=table.index, dtype=object)
        best = totals.loc[totals.groupby("Month")["Minutes"].idxmax()]
        return best.set_index("Month")[column].reindex(table["Month"])

    table["Top artist"] = list(winner("artist_name", "artist"))
    table["Top album"] = list(winner("album_name", "album"))
    if rows is not None and not rows.empty:
        genres = (
            rows.groupby(["Month", "Genre"], observed=True)["_minutes"]
            .sum()
            .reset_index(name="Minutes")
        )
        best = genres.loc[genres.groupby("Month")["Minutes"].idxmax()]
        table["Top genre"] = list(best.set_index("Month")["Genre"].reindex(table["Month"]))
    else:
        table["Top genre"] = "Unknown"
    return table[columns]
