"""Pure pandas helpers for the dashboard's Wrapped-style visuals."""

from __future__ import annotations

from datetime import timedelta

import pandas as pd

MONTH_FORMAT = "%Y-%m-01"


def _month_column(frame: pd.DataFrame) -> pd.Series:
    """Bucket local timestamps into month-start dates."""
    return pd.to_datetime(frame["local_dt"].dt.strftime(MONTH_FORMAT))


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
            Streams=("track_name", "size"),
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
            Streams=("track_name", "size"),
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
