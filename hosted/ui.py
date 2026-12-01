"""Pure pandas helpers for the hosted Streamlit front-end.

Keeping these out of ``hosted_app.py`` means the filters, summaries and search
can be tested without booting Streamlit or touching a database.
"""

from __future__ import annotations

from datetime import date
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pandas as pd

from spotify_history.analytics import monthly_summary, share_table

DAY_ORDER = [
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
]
HISTORY_COLUMNS = ["Played at", "Track", "Artist", "Album", "Minutes", "Source"]


def resolve_timezone(name: str | None) -> ZoneInfo:
    """Return a tzinfo, falling back to UTC for blank/unknown names."""
    if name:
        try:
            return ZoneInfo(name.strip())
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return ZoneInfo("UTC")


def prepare_frame(frame: pd.DataFrame, tz_name: str | None) -> pd.DataFrame:
    """Add local time columns used by every table and chart."""
    work = frame.copy()
    if work.empty:
        for column in ("played_dt", "local_dt", "day_date", "hour", "day", "_minutes"):
            work[column] = pd.Series(dtype="object")
        return work

    work["played_dt"] = pd.to_datetime(
        work["played_at"], utc=True, errors="coerce"
    )
    work = work[work["played_dt"].notna()].copy()
    zone = resolve_timezone(tz_name)
    work["local_dt"] = work["played_dt"].dt.tz_convert(zone)
    work["day_date"] = work["local_dt"].dt.strftime("%Y-%m-%d")
    work["hour"] = work["local_dt"].dt.hour
    work["day"] = pd.Categorical(
        work["local_dt"].dt.day_name(), categories=DAY_ORDER, ordered=True
    )
    work["_minutes"] = (
        pd.to_numeric(work["ms_played"], errors="coerce").fillna(0).clip(lower=0)
        / 60_000
    )
    return work


def filter_by_dates(
    frame: pd.DataFrame, start: date | None, end: date | None
) -> pd.DataFrame:
    """Inclusive local-date filter; either bound may be omitted."""
    if frame.empty:
        return frame
    work = frame
    if start is not None:
        work = work[work["day_date"] >= start.isoformat()]
    if end is not None:
        work = work[work["day_date"] <= end.isoformat()]
    return work


def summary_metrics(frame: pd.DataFrame) -> dict[str, object]:
    """Numbers for the KPI row; safe on an empty frame."""
    if frame.empty:
        return {
            "streams": 0,
            "minutes": 0.0,
            "hours": 0.0,
            "tracks": 0,
            "artists": 0,
            "albums": 0,
            "active_days": 0,
            "first_day": None,
            "last_day": None,
        }
    minutes = float(frame["_minutes"].sum())
    return {
        "streams": int(len(frame)),
        "minutes": minutes,
        "hours": minutes / 60,
        "tracks": int(frame["track_uri"].nunique()),
        "artists": int(frame["artist_name"].nunique()),
        "albums": int(frame["album_name"].nunique()),
        "active_days": int(frame["day_date"].nunique()),
        "first_day": frame["day_date"].min(),
        "last_day": frame["day_date"].max(),
    }


def search_frame(
    frame: pd.DataFrame, query: str, *, limit: int = 2_000
) -> pd.DataFrame:
    """Case-insensitive search over track, artist and album, newest first."""
    if frame.empty:
        return frame
    text = (query or "").strip()
    work = frame
    if text:
        columns = ["track_name", "artist_name", "album_name"]
        mask = pd.Series(False, index=work.index)
        for column in columns:
            mask |= (
                work[column]
                .fillna("")
                .astype(str)
                .str.contains(text, case=False, regex=False)
            )
        work = work[mask]
    return work.sort_values("played_dt", ascending=False).head(max(limit, 0))


def history_view(frame: pd.DataFrame, *, limit: int = 2_000) -> pd.DataFrame:
    """Rows shaped for ``st.dataframe``, with minutes instead of raw ms."""
    if frame.empty:
        return pd.DataFrame(columns=HISTORY_COLUMNS)
    work = frame.sort_values("played_dt", ascending=False).head(max(limit, 0))
    view = pd.DataFrame(
        {
            "Played at": work["local_dt"].dt.strftime("%Y-%m-%d %H:%M"),
            "Track": work["track_name"].fillna("(unknown track)"),
            "Artist": work["artist_name"].fillna("(unknown artist)"),
            "Album": work["album_name"].fillna("(unknown album)"),
            "Minutes": work["_minutes"].round(2),
            "Source": work["source"].map(
                {"api": "Spotify API", "extended_history": "Export"}
            ).fillna(work["source"]),
        }
    )
    return view[HISTORY_COLUMNS]


def top_table(frame: pd.DataFrame, key: str, *, limit: int = 10) -> pd.DataFrame:
    """Top tracks/artists/albums by minutes, with percentage share."""
    table = share_table(frame, key, limit=limit)
    labels = {
        "track_name": "Track",
        "artist_name": "Artist",
        "album_name": "Album",
    }
    return table.rename(columns={key: labels.get(key, key)})


def monthly_table(frame: pd.DataFrame) -> pd.DataFrame:
    """Month-start, minutes and stream counts for the trend chart."""
    table = monthly_summary(frame)
    if table.empty:
        return pd.DataFrame(columns=["Month", "Minutes", "Streams", "Tracks", "Artists"])
    return table


def hourly_table(frame: pd.DataFrame) -> pd.DataFrame:
    """Minutes and streams by local hour of day."""
    if frame.empty:
        return pd.DataFrame(columns=["Hour", "Minutes", "Streams"])
    return (
        frame.groupby("hour", observed=True)
        .agg(Minutes=("_minutes", "sum"), Streams=("track_name", "size"))
        .reset_index()
        .rename(columns={"hour": "Hour"})
    )


def daily_table(frame: pd.DataFrame) -> pd.DataFrame:
    """Minutes per local day, used for a compact activity chart."""
    if frame.empty:
        return pd.DataFrame(columns=["Day", "Minutes"])
    table = (
        frame.groupby("day_date", observed=True)["_minutes"]
        .sum()
        .reset_index()
        .rename(columns={"day_date": "Day", "_minutes": "Minutes"})
    )
    table["Day"] = pd.to_datetime(table["Day"], errors="coerce")
    return table.dropna(subset=["Day"])
