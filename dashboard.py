"""Local Streamlit dashboard for the unified Spotify listening database.

Run with:  streamlit run dashboard.py
Everything is computed locally from spotify_history.db; nothing is uploaded.
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import altair as alt
import numpy as np
import pandas as pd
import streamlit as st
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from spotify_history.analytics import (
    DENSITY_DIMENSIONS,
    active_streaks,
    activity_density,
    album_library,
    artist_genre_heatmap,
    artist_library,
    artist_quadrants,
    calendar_heatmap,
    daily_activity,
    day_of_month_average,
    discovery_curve,
    discovery_split,
    genre_diversity,
    genre_monthly,
    genre_rows,
    genre_share_table,
    genre_summary,
    hour_of_day_average,
    library_search_mask,
    library_suggestions,
    listening_dna,
    listening_sessions,
    month_fingerprint,
    month_of_year_average,
    monthly_activity,
    monthly_summary,
    share_table,
    top_artist_months,
    top_song_each_month,
    track_library,
    track_loyalty_bins,
    weekday_average,
    weekly_activity,
    yearly_activity,
)
from spotify_history.config import DB_PATH
from spotify_history.db import (
    connect,
    count_streams,
    db_fingerprint,
    load_media as db_load_media,
)
from spotify_history.genres import load_all_genres
from spotify_history.utils import date_range_bounds

ISO_UTC = "%Y-%m-%dT%H:%M:%SZ"
DAY_ORDER = [
    "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday",
]
RANGES = (
    "Last 7 days",
    "Last 30 days",
    "Year-to-date",
    "Specific year",
    "Custom range",
    "All time",
)
TOP_N = 100
MIN_HEARD_MS = 30_000
SCORE_TRACK_CAP = 15
SCORE_MIN_MINUTES_PER_TRACK = 3

st.set_page_config(page_title="Spotify Listening History", page_icon="🎧", layout="wide")


@st.cache_data(ttl=120, show_spinner="Reading SQLite database…")
def load_streams(
    db_path: str,
    start_iso: str | None,
    end_iso: str | None,
    fingerprint: tuple[tuple[int, int], ...],
) -> pd.DataFrame:
    """Read streams from SQLite; a missing database yields an empty frame."""
    path = Path(db_path).expanduser()
    if not path.exists():
        return pd.DataFrame()
    query = "SELECT * FROM streams"
    params: list[str] = []
    clauses: list[str] = []
    if start_iso:
        clauses.append("played_at >= ?")
        params.append(start_iso)
    if end_iso:
        clauses.append("played_at < ?")
        params.append(end_iso)
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY played_at DESC"
    try:
        conn = connect(path, readonly=True)
    except sqlite3.OperationalError:
        return pd.DataFrame()
    try:
        return pd.read_sql_query(query, conn, params=params)
    finally:
        conn.close()


@st.cache_data(ttl=120, show_spinner="Loading artwork…")
def load_artwork(
    db_path: str, fingerprint: tuple[tuple[int, int], ...]
) -> dict[tuple[str, str], str]:
    """Cached album covers / artist photos from the media table."""
    return db_load_media(db_path)


@st.cache_data(ttl=120, show_spinner="Loading genres…")
def load_genres(
    db_path: str, fingerprint: tuple[tuple[int, int], ...]
) -> dict[str, list[str]]:
    """Cached artist genres from Spotify plus local overrides."""
    return load_all_genres(db_path)


def cover_for(
    key: str,
    name: str,
    media: dict[tuple[str, str], str],
    album_map: pd.Series | None = None,
) -> str | None:
    """Look up an image URL for a ranked entity."""
    if key == "artist_name":
        return media.get(("artist", name))
    if key == "album_name":
        return media.get(("album", name))
    # Tracks fall back to their album cover.
    album = album_map.get(name) if album_map is not None else None
    return media.get(("track", name)) or (
        media.get(("album", album)) if isinstance(album, str) else None
    )


def ranked(
    frame: pd.DataFrame,
    key: str,
    mode: str,
    media: dict[tuple[str, str], str],
    limit: int = TOP_N,
) -> pd.DataFrame:
    """Top N rows by stream count or by total minutes, with artwork URLs."""
    if mode == "count":
        table = frame.groupby(key, dropna=True).size().reset_index(name="Streams")
        value = "Streams"
    else:
        table = frame.groupby(key, dropna=True)["_minutes"].sum().reset_index(name="Minutes")
        value = "Minutes"
    table = table.sort_values(value, ascending=False).head(limit).reset_index(drop=True)
    album_map = (
        frame.groupby("track_name", dropna=True)["album_name"].first()
        if key == "track_name"
        else None
    )
    table.insert(0, "Cover", [cover_for(key, name, media, album_map) for name in table[key]])
    return table


def album_table(
    frame: pd.DataFrame,
    media: dict[tuple[str, str], str],
    mode: str,
    limit: int = TOP_N,
) -> pd.DataFrame:
    """Album leaderboard grouped by artist + album, with a balanced whole-album score."""
    base_columns = ["Cover", "Album", "Tracks heard", "Minutes", "Streams", "Top song %"]
    columns = (
        ["Cover", "Album", "Score", *base_columns[2:]]
        if mode == "balance"
        else base_columns
    )
    work = frame.dropna(subset=["album_name"]).copy()
    if work.empty:
        return pd.DataFrame(columns=columns)

    work["Album"] = work["artist_name"].fillna("Unknown artist") + " — " + work["album_name"]
    work["_minutes"] = pd.to_numeric(work["_minutes"], errors="coerce").fillna(0)
    work["_heard"] = pd.to_numeric(work["ms_played"], errors="coerce").fillna(0) >= MIN_HEARD_MS

    grouped = work.groupby("Album", dropna=False)
    table = pd.DataFrame(
        {
            "Tracks heard": grouped.apply(
                lambda g: g.loc[g["_heard"], "track_name"].nunique(), include_groups=False
            ),
            "Minutes": grouped["_minutes"].sum(),
            "Streams": grouped.size(),
        }
    ).reset_index()

    top_share = grouped.apply(
        lambda g: (
            g.groupby("track_name")["_minutes"].sum().max() / g["_minutes"].sum()
            if g["_minutes"].sum() > 0
            else 0.0
        ),
        include_groups=False,
    )
    table["Top song %"] = table["Album"].map(top_share).fillna(0) * 100
    album_names = work.drop_duplicates("Album").set_index("Album")["album_name"]
    table["Cover"] = table["Album"].map(
        lambda label: media.get(("album", album_names.get(label)))
    )

    capped = table["Tracks heard"].clip(upper=SCORE_TRACK_CAP)
    spread = 1 - table["Top song %"] / 100
    engagement = (
        table["Minutes"] / (capped * SCORE_MIN_MINUTES_PER_TRACK)
    ).replace([np.inf, -np.inf], 0).clip(upper=1).fillna(0)

    def scaled_log(series: pd.Series) -> pd.Series:
        ceiling = np.log1p(float(series.max()))
        if ceiling <= 0:
            return pd.Series(0.0, index=series.index)
        return series.map(lambda value: np.log1p(float(value)) / ceiling)

    cap_max = float(capped.max())
    track_part = np.sqrt(capped) / np.sqrt(cap_max) if cap_max > 0 else 0.0
    base = 100 * (
        0.30 * scaled_log(table["Streams"])
        + 0.40 * scaled_log(table["Minutes"])
        + 0.30 * track_part
    )
    table["Score"] = (base * spread * engagement).round(1)

    if mode == "balance":
        primary, secondary = "Score", "Minutes"
    elif mode == "breadth":
        primary, secondary = "Tracks heard", "Minutes"
    else:
        primary, secondary = "Minutes", "Tracks heard"
    table = table.sort_values([primary, secondary], ascending=False).head(limit)
    return table[columns].reset_index(drop=True)


def show_albums(
    frame: pd.DataFrame,
    media: dict[tuple[str, str], str],
    limit: int = TOP_N,
) -> None:
    """Show balanced, breadth, and total-time album leaderboards side by side."""
    st.subheader(f"Top {limit} albums")
    balanced = album_table(frame, media, "balance", limit)
    breadth = album_table(frame, media, "breadth", limit)
    minutes = album_table(frame, media, "minutes", limit)
    if balanced.empty:
        st.caption("No data in this date range.")
        return

    st.caption(
        "Albums are grouped by artist and album. **Score** (0–100) mixes plays (30%), "
        "listening time (40%), and different tracks heard (30%, capped at "
        f"{SCORE_TRACK_CAP}). It is reduced when one song dominates or when many tracks "
        f"were only skimmed (<{SCORE_MIN_MINUTES_PER_TRACK} min each). 'Tracks heard' counts "
        f"songs played ≥{MIN_HEARD_MS // 1000} s; 'Top song %' exposes single-song repetition."
    )

    score_col, breadth_col, minutes_col = st.columns(3)
    for column, table, value, caption in (
        (score_col, balanced, "Score", "Balanced whole-album score"),
        (breadth_col, breadth, "Tracks heard", "By different tracks heard"),
        (minutes_col, minutes, "Minutes", "By total minutes played"),
    ):
        with column:
            st.caption(caption)
            config = {
                "Cover": st.column_config.ImageColumn("Cover", width="small"),
                "Score": st.column_config.NumberColumn("Score", format="%.1f"),
                "Minutes": st.column_config.NumberColumn("Minutes", format="%.0f"),
                "Top song %": st.column_config.NumberColumn("Top song %", format="%.0f%%"),
            }
            st.dataframe(
                table,
                hide_index=True,
                width="stretch",
                column_config=config,
            )
            st.altair_chart(bar_chart(table, "Album", value), width="stretch")


def bar_chart(table: pd.DataFrame, key: str, value: str) -> alt.Chart:
    """Horizontal bar chart for a ranked table."""
    tip_format = ",.0f" if value in {"Streams", "Tracks heard"} else ",.1f"
    return (
        alt.Chart(table)
        .mark_bar(color="#1DB954")
        .encode(
            x=alt.X(f"{value}:Q", title=value),
            y=alt.Y(f"{key}:N", sort="-x", title=None),
            tooltip=[
                alt.Tooltip(f"{key}:N"),
                alt.Tooltip(f"{value}:Q", format=tip_format),
            ],
        )
        .properties(height=max(320, min(1200, len(table) * 24)))
    )


def show_rankings(
    frame: pd.DataFrame,
    key: str,
    label: str,
    media: dict[tuple[str, str], str],
    limit: int = TOP_N,
) -> None:
    """Show play-count and minutes leaderboards side by side."""
    st.subheader(f"Top {limit} {label}")
    count_table = ranked(frame, key, "count", media, limit)
    minute_table = ranked(frame, key, "minutes", media, limit)
    if count_table.empty:
        st.caption("No data in this date range.")
        return

    left, right = st.columns(2)
    for column, table, value, caption in (
        (left, count_table, "Streams", "By play count"),
        (right, minute_table, "Minutes", "By total minutes played"),
    ):
        with column:
            st.caption(caption)
            config = {"Cover": st.column_config.ImageColumn("Cover", width="small")}
            if value == "Minutes":
                config["Minutes"] = st.column_config.NumberColumn("Minutes", format="%.1f")
            st.dataframe(
                table,
                hide_index=True,
                width="stretch",
                column_config=config,
            )
            st.altair_chart(bar_chart(table, key, value), width="stretch")


def donut_chart(
    table: pd.DataFrame, label: str, *, extra: tuple[str, ...] = ()
) -> alt.Chart:
    """Donut chart for a share table with Minutes and Share % columns."""
    tooltip = [
        alt.Tooltip(f"{label}:N"),
        alt.Tooltip("Minutes:Q", format=",.1f"),
        alt.Tooltip("Share %:Q", format=",.1f"),
    ]
    for column in extra:
        if column in table.columns:
            tooltip.append(alt.Tooltip(f"{column}:Q", format=",.0f"))
    return (
        alt.Chart(table)
        .mark_arc(innerRadius=58, outerRadius=105)
        .encode(
            theta=alt.Theta("Minutes:Q", stack=True),
            color=alt.Color(
                f"{label}:N",
                scale=alt.Scale(scheme="tableau10"),
                legend=alt.Legend(title=None),
            ),
            tooltip=tooltip,
        )
        .properties(height=250)
    )


def render_wrapped(
    frame: pd.DataFrame,
    media: dict[tuple[str, str], str],
    tz_name: str,
) -> None:
    """Spotify Wrapped-style highlights for the selected range."""
    st.subheader("Wrapped-style highlights")

    top_artist = (
        frame.groupby("artist_name")["_minutes"].sum().idxmax()
        if not frame.empty else "-"
    )
    top_track = (
        frame.groupby("track_name")["_minutes"].sum().idxmax()
        if not frame.empty else "-"
    )
    album_winner = album_table(frame, media, "minutes", limit=1)
    top_album = album_winner.iloc[0]["Album"] if not album_winner.empty else "-"
    top_hour = frame.groupby("hour")["_minutes"].sum().idxmax()
    active_hour = f"{int(top_hour):02d}:00"
    day_minutes = frame.groupby("day_date")["_minutes"].sum()
    peak_day = f"{day_minutes.idxmax()} · {day_minutes.max():,.0f} min"

    sessions = listening_sessions(frame)
    if sessions.empty:
        longest = "-"
    else:
        winner = sessions.iloc[0]
        longest = f"{winner['Start']:%d %b %Y} · {winner['Minutes']:,.0f} min"

    w1, w2, w3 = st.columns(3)
    w1.metric("Top artist", top_artist)
    w2.metric("Top track", top_track)
    w3.metric("Top album", top_album)
    w4, w5, w6 = st.columns(3)
    w4.metric("Most active hour", active_hour)
    w5.metric("Peak day", peak_day)
    w6.metric("Longest session", longest)
    st.caption(f"Times use {tz_name.strip() or 'UTC'}; a 30-minute gap starts a new session.")

    artist_share = share_table(frame, "artist_name", limit=8)
    track_share = share_table(frame, "track_name", limit=8)
    if not artist_share.empty:
        st.caption("Where your listening minutes went")
        left, right = st.columns(2)
        with left:
            st.caption("Top artists")
            st.altair_chart(donut_chart(artist_share, "artist_name"), width="stretch")
        with right:
            st.caption("Top tracks")
            st.altair_chart(donut_chart(track_share, "track_name"), width="stretch")
        top_ten = share_table(frame, "artist_name", limit=10)
        concentration = top_ten.loc[top_ten["artist_name"] != "Other", "Share %"].sum()
        st.caption(f"Your top 10 artists make up {concentration:.1f}% of listening minutes.")

    monthly = monthly_summary(frame)
    if not monthly.empty:
        st.caption("Listening by month")
        base = alt.Chart(monthly).encode(
            x=alt.X("Month:T", title="Month"),
            y=alt.Y("Minutes:Q", title="Minutes"),
        )
        st.altair_chart(
            alt.layer(
                base.mark_area(opacity=0.22, color="#1DB954"),
                base.mark_line(point=True, color="#1DB954"),
            ).properties(height=240),
            width="stretch",
        )

    artist_months = top_artist_months(frame)
    if not artist_months.empty:
        st.caption("Your top artists across the timeline")
        st.altair_chart(
            alt.Chart(artist_months)
            .mark_area(opacity=0.85)
            .encode(
                x=alt.X("Month:T", title="Month"),
                y=alt.Y("Minutes:Q", title="Minutes", stack=True),
                color=alt.Color(
                    "Artist:N", title=None, scale=alt.Scale(scheme="tableau10")
                ),
                tooltip=[
                    alt.Tooltip("Month:T", title="Month"),
                    alt.Tooltip("Artist:N"),
                    alt.Tooltip("Minutes:Q", format=",.1f"),
                ],
            )
            .properties(height=260),
            width="stretch",
        )

    discovery = discovery_split(frame)
    if not discovery.empty:
        st.caption("New tracks vs repeat plays (first heard within the selected range)")
        st.altair_chart(
            alt.Chart(discovery)
            .mark_bar()
            .encode(
                x=alt.X("Month:T", title="Month"),
                y=alt.Y("Streams:Q", title="Streams", stack=True),
                color=alt.Color(
                    "Kind:N",
                    title=None,
                    scale=alt.Scale(
                        domain=["New track", "Repeat play"],
                        range=["#1DB954", "#6c757d"],
                    ),
                ),
                tooltip=[
                    alt.Tooltip("Month:T", title="Month"),
                    alt.Tooltip("Kind:N"),
                    alt.Tooltip("Streams:Q"),
                ],
            )
            .properties(height=220),
            width="stretch",
        )

    calendar = calendar_heatmap(frame)
    if not calendar.empty:
        st.caption("Listening calendar (darker weeks mean more minutes)")
        st.altair_chart(
            alt.Chart(calendar)
            .mark_rect()
            .encode(
                x=alt.X(
                    "Week:T",
                    title=None,
                    axis=alt.Axis(format="%b %Y", labelAngle=-45),
                ),
                y=alt.Y("Day:N", sort=DAY_ORDER, title=None),
                color=alt.Color("Minutes:Q", scale=alt.Scale(scheme="greens")),
                tooltip=[
                    alt.Tooltip("Week:T", title="Week of", format="%Y-%m-%d"),
                    alt.Tooltip("Day:N"),
                    alt.Tooltip("Minutes:Q", format=",.1f"),
                ],
            )
            .properties(height=220),
            width="stretch",
        )

    if not sessions.empty:
        longest_ten = sessions.head(10).copy()
        longest_ten["Session"] = longest_ten["Start"].dt.strftime("%d %b %Y %H:%M")
        st.caption("Longest listening sessions")
        st.altair_chart(
            alt.Chart(longest_ten)
            .mark_bar(color="#1DB954")
            .encode(
                x=alt.X("Minutes:Q", title="Minutes"),
                y=alt.Y("Session:N", sort="-x", title=None),
                tooltip=[
                    alt.Tooltip("Session:N"),
                    alt.Tooltip("Minutes:Q", format=",.1f"),
                    alt.Tooltip("Streams:Q"),
                    alt.Tooltip("Tracks:Q"),
                ],
            )
            .properties(height=300),
            width="stretch",
        )

    monthly_top = top_song_each_month(frame)
    if not monthly_top.empty:
        winners = monthly_top.copy()
        winners["Cover"] = [
            media.get(("track", row.Track)) or media.get(("album", row.Album))
            for row in winners.itertuples(index=False)
        ]
        winners["Month"] = winners["Month"].dt.strftime("%b %Y")
        winners = winners[["Cover", "Month", "Track", "Artist", "Minutes"]]
        st.caption("Number-one track each month")
        st.dataframe(
            winners,
            hide_index=True,
            width="stretch",
            column_config={
                "Cover": st.column_config.ImageColumn("Cover", width="small"),
                "Minutes": st.column_config.NumberColumn("Minutes", format="%.0f"),
            },
        )


def ordinal_day(day: int) -> str:
    """Human-readable ordinal for a day of the month (1st, 2nd, 3rd, 21st…)."""
    if 10 <= day % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return f"{day}{suffix}"


def activity_period_label(step: str, value: object) -> str:
    """Format a timeline bucket for the busiest-periods table."""
    if step == "Year":
        return str(int(value))
    stamp = pd.Timestamp(value)
    return stamp.strftime("%b %Y") if step == "Month" else stamp.strftime("%d %b %Y")


DENSITY_SPLITS = (None, "Weekday", "Month", "Year")
SELF_SPLIT = {"Day of week": "Weekday", "Month of year": "Month"}


def density_axis(dimension: str) -> tuple[list[float], str, int]:
    """Centered ticks and a label expression for a density dimension's x axis."""
    spec = DENSITY_DIMENSIONS[dimension]
    lo = float(spec["bounds"][0])
    labels = list(spec["labels"])
    centers = [lo + position + 0.5 for position in range(len(labels))]
    if len(labels) > 31:
        stride, angle = 4, -45
    elif len(labels) > 12:
        stride, angle = 2, 0
    else:
        stride, angle = 1, 0
    values = centers[::stride]
    ticks = labels[::stride]
    expression = "''"
    for value, label in reversed(list(zip(values, ticks))):
        expression = f"datum.value == {value:g} ? '{label}' : " + expression
    return values, expression, angle


def density_chart(
    curve: pd.DataFrame, dimension: str, split_by: str | None, height: int = 300
) -> alt.Chart:
    """Draw a smooth density curve, with a line per split when one is set."""
    if curve.empty:
        return alt.Chart(pd.DataFrame({"Value": [], "Density": []})).mark_line()

    spec = DENSITY_DIMENSIONS[dimension]
    lo = float(spec["bounds"][0])
    labels = list(spec["labels"])
    plot = curve.copy()
    positions = np.rint(plot["Value"].to_numpy() - lo - 0.5).astype(int)
    positions = np.clip(positions, 0, len(labels) - 1)
    plot["Bucket"] = [labels[position] for position in positions]

    values, label_expr, angle = density_axis(dimension)
    encoding: dict[str, object] = {
        "x": alt.X(
            "Value:Q",
            title=dimension,
            axis=alt.Axis(values=values, labelExpr=label_expr, labelAngle=angle),
        ),
        "y": alt.Y("Density:Q", title="Listening density (minutes)"),
        "tooltip": [
            alt.Tooltip("Bucket:N", title=dimension),
            alt.Tooltip("Density:Q", format=",.2f"),
        ],
    }
    if split_by is not None:
        encoding["tooltip"] = [
            alt.Tooltip("Split:N", title=split_by),
            alt.Tooltip("Bucket:N", title=dimension),
            alt.Tooltip("Density:Q", format=",.2f"),
        ]

    base = alt.Chart(plot)
    if split_by is None:
        chart = alt.layer(
            base.mark_area(
                opacity=0.18, color="#1DB954", interpolate="monotone"
            ).encode(**encoding),
            base.mark_line(
                color="#1DB954", strokeWidth=2.4, interpolate="monotone"
            ).encode(**encoding),
        )
    else:
        palette = "tableau20" if plot["Split"].nunique() > 10 else "tableau10"
        chart = base.mark_line(
            strokeWidth=2.2, interpolate="monotone"
        ).encode(
            color=alt.Color(
                "Split:N",
                sort=alt.SortField("Split order"),
                scale=alt.Scale(scheme=palette),
                legend=alt.Legend(title=split_by, orient="bottom", columns=7),
            ),
            **encoding,
        )
    return chart.properties(height=height)


def render_density_chart(
    frame: pd.DataFrame,
    dimension: str,
    split_by: str | None,
    *,
    height: int = 300,
) -> None:
    """Render one density view with its title and chart."""
    caption = dimension if split_by is None else f"{dimension} × {split_by}"
    st.caption(caption)
    st.altair_chart(
        density_chart(
            activity_density(frame, dimension, split_by), dimension, split_by, height
        ),
        width="stretch",
    )


def render_activity_patterns(frame: pd.DataFrame, tz_name: str) -> None:
    """Average activity by time bucket plus full-calendar and timeline views."""
    st.subheader("Activity patterns")
    hours = hour_of_day_average(frame)
    weekdays = weekday_average(frame)
    dates = day_of_month_average(frame)
    months_of_year = month_of_year_average(frame)

    peak_hour = hours.loc[hours["Avg minutes"].idxmax()]
    peak_weekday = weekdays.loc[weekdays["Avg minutes"].idxmax()]
    peak_date = dates.loc[dates["Avg minutes"].idxmax()]
    peak_month = months_of_year.loc[months_of_year["Avg minutes"].idxmax()]
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Peak hour", f"{int(peak_hour['Hour']):02d}:00")
    m2.metric("Peak weekday", peak_weekday["Day name"])
    m3.metric("Peak day of month", ordinal_day(int(peak_date["Day"])))
    m4.metric("Peak month", peak_month["Month name"])
    st.caption(
        "Averages divide your minutes by the number of days, weeks, months, or years "
        "in the selected range; empty buckets count as zero. Times use "
        f"{tz_name.strip() or 'UTC'}."
    )

    def average_chart(table: pd.DataFrame, x: alt.X, tip: str) -> alt.Chart:
        return (
            alt.Chart(table)
            .mark_bar(color="#1DB954")
            .encode(
                x=x,
                y=alt.Y("Avg minutes:Q", title="Avg minutes"),
                tooltip=[
                    alt.Tooltip(tip),
                    alt.Tooltip("Avg minutes:Q", format=",.2f"),
                    alt.Tooltip("Avg streams:Q", format=",.2f"),
                    alt.Tooltip("Minutes:Q", title="Total minutes", format=",.1f"),
                    alt.Tooltip("Streams:Q", title="Total streams"),
                ],
            )
            .properties(height=240)
        )

    c1, c2 = st.columns(2)
    with c1:
        st.caption("Average minutes by hour of day")
        st.altair_chart(
            average_chart(hours, alt.X("Hour:O", title="Hour"), "Hour:O"),
            width="stretch",
        )
    with c2:
        st.caption("Average minutes by day of week")
        st.altair_chart(
            average_chart(
                weekdays,
                alt.X("Day name:N", sort=alt.SortField("Day"), title=None),
                "Day name:N",
            ),
            width="stretch",
        )
    c3, c4 = st.columns(2)
    with c3:
        st.caption("Average minutes by day of month")
        st.altair_chart(
            average_chart(dates, alt.X("Day:O", title="Day of month"), "Day:O"),
            width="stretch",
        )
    with c4:
        st.caption("Average minutes by month of year")
        st.altair_chart(
            average_chart(
                months_of_year,
                alt.X("Month name:N", sort=alt.SortField("Month"), title=None),
                "Month name:N",
            ),
            width="stretch",
        )

    st.divider()
    st.caption("Full timeline — pick a time step")
    step = st.radio(
        "Time step", ("Day", "Week", "Month", "Year"),
        horizontal=True, key="activity_time_step",
    )
    builders = {
        "Day": daily_activity,
        "Week": weekly_activity,
        "Month": monthly_activity,
        "Year": yearly_activity,
    }
    period_col = {"Day": "Day", "Week": "Week", "Month": "Month", "Year": "Year"}[step]
    timeline = builders[step](frame).copy()
    x_field = f"{period_col}:O" if step == "Year" else f"{period_col}:T"
    x_title = "Year" if step == "Year" else step
    x_tooltip = (
        alt.Tooltip("Year:O", title="Year")
        if step == "Year"
        else alt.Tooltip(x_field, title=step, format="%b %Y" if step == "Month" else "%Y-%m-%d")
    )
    timeline_tooltip = [
        x_tooltip,
        alt.Tooltip("Minutes:Q", format=",.1f"),
        alt.Tooltip("Streams:Q"),
    ]
    if "Active days" in timeline.columns:
        timeline_tooltip.append(alt.Tooltip("Active days:Q"))
    if "Active hours" in timeline.columns:
        timeline_tooltip.append(alt.Tooltip("Active hours:Q"))

    if step == "Day":
        timeline["7-day average"] = timeline["Minutes"].rolling(7, min_periods=1).mean()
        st.altair_chart(
            alt.layer(
                alt.Chart(timeline)
                .mark_line(point=True, color="#1DB954")
                .encode(
                    x=alt.X(x_field, title=x_title),
                    y=alt.Y("Minutes:Q", title="Minutes"),
                    tooltip=timeline_tooltip,
                ),
                alt.Chart(timeline)
                .mark_line(color="#b49bff", strokeWidth=2)
                .encode(
                    x=alt.X(x_field),
                    y=alt.Y("7-day average:Q", title="7-day average"),
                ),
            ).properties(height=260),
            width="stretch",
        )
    else:
        st.altair_chart(
            alt.Chart(timeline)
            .mark_bar(color="#1DB954")
            .encode(
                x=alt.X(x_field, title=x_title),
                y=alt.Y("Minutes:Q", title="Minutes"),
                tooltip=timeline_tooltip,
            )
            .properties(height=260),
            width="stretch",
        )

    busiest = timeline.sort_values("Minutes", ascending=False).head(10).copy()
    busiest["Period"] = busiest[period_col].map(
        lambda value: activity_period_label(step, value)
    )
    show_columns = ["Period", "Minutes", "Streams"]
    for extra in ("Active days", "Active hours", "Active months"):
        if extra in busiest.columns:
            show_columns.append(extra)
    st.caption(f"Busiest {step.lower()}s")
    st.dataframe(
        busiest[show_columns],
        hide_index=True,
        width="stretch",
        column_config={"Minutes": st.column_config.NumberColumn("Minutes", format="%.1f")},
    )

    st.divider()
    st.caption(
        "Smooth density — continuous curves instead of blocky heatmaps. "
        "The area under each curve is listening time, so taller peaks mean more minutes."
    )

    dimensions = list(DENSITY_DIMENSIONS)
    explorer_left, explorer_right = st.columns(2)
    with explorer_left:
        dimension = st.selectbox(
            "Time dimension", dimensions, key="activity_density_dimension"
        )
    available_splits = [
        split
        for split in DENSITY_SPLITS
        if split is None or split != SELF_SPLIT.get(dimension)
    ]
    with explorer_right:
        split_by = st.selectbox(
            "Split by",
            available_splits,
            format_func=lambda value: "Nothing" if value is None else value,
            key="activity_density_split",
        )
    render_density_chart(frame, dimension, split_by, height=340)

    st.caption("Quick comparisons")
    presets = [
        ("Hour of day", "Weekday"),
        ("Hour of day", "Year"),
        ("Day of week", "Month"),
        ("Month of year", "Year"),
        ("Day of month", "Month"),
        ("Week of year", "Year"),
    ]
    preset_columns = st.columns(2)
    for index, (preset_dimension, preset_split) in enumerate(presets):
        with preset_columns[index % 2]:
            render_density_chart(
                frame, preset_dimension, preset_split, height=240
            )

    if st.checkbox(
        "Show every dimension × split combination",
        key="activity_all_densities",
        help="Renders all remaining smoothed views in one grid.",
    ):
        combinations = [
            (combo_dimension, combo_split)
            for combo_dimension in dimensions
            for combo_split in DENSITY_SPLITS
            if combo_split is None
            or combo_split != SELF_SPLIT.get(combo_dimension)
        ]
        all_columns = st.columns(2)
        for index, (combo_dimension, combo_split) in enumerate(combinations):
            with all_columns[index % 2]:
                render_density_chart(
                    frame, combo_dimension, combo_split, height=220
                )


def render_genres(frame: pd.DataFrame, genres: dict[str, list[str]]) -> None:
    """Spotify-genre analytics, including shares, evolution, and artist mapping."""
    st.subheader("Genre universe")
    if not genres:
        st.info(
            "No genres cached yet. Run `python fetch_genres.py --max-artists 200` when Spotify's "
            "API limit allows it, or add `data/artist_genres.json` with manual overrides. "
            "The dashboard only reads the local cache.",
            icon="ℹ️",
        )
        return

    rows = genre_rows(frame, genres)
    summary = genre_summary(rows)
    if rows.empty or summary.empty:
        st.info("No cached genres match the artists in this date range.")
        return

    known = summary[summary["Genre"] != "Unknown"] if "Unknown" in set(summary["Genre"]) else summary
    total_minutes = float(frame["_minutes"].sum())
    unknown_minutes = float(
        summary.loc[summary["Genre"] == "Unknown", "Minutes"].sum()
        if "Unknown" in set(summary["Genre"]) else 0
    )
    coverage = 100 * (1 - unknown_minutes / total_minutes) if total_minutes else 0
    g1, g2, g3, g4 = st.columns(4)
    g1.metric("Top genre", known.iloc[0]["Genre"] if not known.empty else "-")
    g2.metric("Genres heard", f"{len(known):,}")
    g3.metric("Genre coverage", f"{coverage:.1f}%")
    g4.metric("Unknown minutes", f"{unknown_minutes:,.0f}")
    st.caption(
        "Genres come from cached Spotify artist data plus `data/artist_genres.json` overrides. "
        "Artists can have several genres, so each play's minutes are split evenly across them "
        "and the totals still match your listening time. 'Unknown' means no genre is cached."
    )

    share = genre_share_table(summary, limit=10)
    if not share.empty:
        left, right = st.columns(2)
        with left:
            st.caption("Genre share of listening minutes")
            st.altair_chart(
                donut_chart(share, "Genre", extra=("Streams", "Artists")),
                width="stretch",
            )
        with right:
            st.caption("Top genres by minutes")
            st.altair_chart(bar_chart(share, "Genre", "Minutes"), width="stretch")
        st.dataframe(
            share,
            hide_index=True,
            width="stretch",
            column_config={
                "Minutes": st.column_config.NumberColumn("Minutes", format="%.1f"),
                "Streams": st.column_config.NumberColumn("Streams", format="%.0f"),
                "Artists": st.column_config.NumberColumn("Artists", format="%.0f"),
                "Share %": st.column_config.NumberColumn("Share %", format="%.1f%%"),
            },
        )

    with st.expander("All genres by minutes", expanded=False):
        st.dataframe(
            summary,
            hide_index=True,
            width="stretch",
            column_config={
                "Minutes": st.column_config.NumberColumn("Minutes", format="%.1f"),
                "Streams": st.column_config.NumberColumn("Streams", format="%.0f"),
                "Artists": st.column_config.NumberColumn("Artists", format="%.0f"),
            },
        )

    st.caption("Genre spotlight — search a family such as doom, black, core, or rock")
    term = st.text_input("Genre name contains", value="doom", key="genre_spotlight")
    if term.strip():
        matched = summary[
            summary["Genre"].str.contains(term.strip(), case=False, na=False)
        ].head(20)
        if matched.empty:
            st.caption(f"No cached genre names contain '{term.strip()}'.")
        else:
            st.altair_chart(bar_chart(matched, "Genre", "Minutes"), width="stretch")
            examples = (
                rows[rows["Genre"].isin(matched["Genre"])]
                .groupby("Genre", observed=True)["Artist"]
                .agg(lambda names: ", ".join(sorted(set(names))[:10]))
                .reindex(matched["Genre"])
            )
            for genre, artists in examples.items():
                if artists:
                    st.caption(f"**{genre}:** {artists}")

    by_month = genre_monthly(rows, limit=8)
    if not by_month.empty:
        st.caption("Genre evolution by month")
        st.altair_chart(
            alt.Chart(by_month)
            .mark_area(opacity=0.85)
            .encode(
                x=alt.X("Month:T", title="Month"),
                y=alt.Y("Minutes:Q", title="Minutes", stack=True),
                color=alt.Color(
                    "Genre:N", title=None, scale=alt.Scale(scheme="tableau10")
                ),
                tooltip=[
                    alt.Tooltip("Month:T", title="Month"),
                    alt.Tooltip("Genre:N"),
                    alt.Tooltip("Minutes:Q", format=",.1f"),
                ],
            )
            .properties(height=260),
            width="stretch",
        )

    diversity = genre_diversity(rows)
    if not diversity.empty:
        st.caption("Genre variety and newly discovered genres by month")
        st.altair_chart(
            alt.layer(
                alt.Chart(diversity)
                .mark_bar(color="#276234")
                .encode(
                    x=alt.X("Month:T", title="Month"),
                    y=alt.Y("New genres:Q", title="New genres"),
                ),
                alt.Chart(diversity)
                .mark_line(point=True, color="#1DB954")
                .encode(
                    x=alt.X("Month:T", title="Month"),
                    y=alt.Y(
                        "Genres:Q",
                        title="Unique genres",
                        axis=alt.Axis(orient="right"),
                    ),
                ),
            ).properties(height=220),
            width="stretch",
        )

    heatmap = artist_genre_heatmap(rows)
    if not heatmap.empty:
        st.caption("Top artists × genres")
        st.altair_chart(
            alt.Chart(heatmap)
            .mark_rect()
            .encode(
                x=alt.X("Genre:N", title=None, axis=alt.Axis(labelAngle=-45)),
                y=alt.Y("Artist:N", title=None),
                color=alt.Color("Minutes:Q", scale=alt.Scale(scheme="greens")),
                tooltip=[
                    alt.Tooltip("Artist:N"),
                    alt.Tooltip("Genre:N"),
                    alt.Tooltip("Minutes:Q", format=",.1f"),
                ],
            )
            .properties(height=max(240, len(heatmap["Artist"].unique()) * 28)),
            width="stretch",
        )


def render_deep_cuts(
    frame: pd.DataFrame,
    genres: dict[str, list[str]],
    media: dict[tuple[str, str], str],
) -> None:
    """Listening-personality charts, streaks, loyalty, and discovery curves."""
    st.subheader("Listening fingerprint")
    sessions = listening_sessions(frame)
    streaks = active_streaks(frame)
    dna = listening_dna(frame, sessions)
    rows = genre_rows(frame, genres) if genres else None

    longest_streak = int(streaks.iloc[0]["Days"]) if not streaks.empty else 0
    one_play = int(
        track_loyalty_bins(frame).loc[lambda t: t["Plays"] == "1", "Tracks"].sum()
    )
    discovery_score = float(dna.loc[dna["Dimension"] == "Discovery", "Score"].iloc[0]) if not dna.empty else 0
    f1, f2, f3, f4 = st.columns(4)
    f1.metric("Longest streak", f"{longest_streak:,} days")
    f2.metric("Discovery score", f"{discovery_score:.0f}/100")
    f3.metric("One-play tracks", f"{one_play:,}")
    f4.metric("Active days", f"{frame['day_date'].nunique():,}")

    if not dna.empty:
        order = list(dna["Dimension"])
        st.caption("Your listening DNA")
        radar_base = alt.Chart(dna).encode(
            theta=alt.Theta("Dimension:N", sort=order, stack=None),
            radius=alt.Radius(
                "Score:Q",
                scale=alt.Scale(type="linear", domain=[0, 100], zero=True),
                title="Score",
            ),
            tooltip=[
                alt.Tooltip("Dimension:N"),
                alt.Tooltip("Score:Q", format=".1f"),
                alt.Tooltip("Detail:N"),
            ],
        )
        left, right = st.columns([1, 2])
        with left:
            st.altair_chart(
                alt.layer(
                    radar_base.mark_area(opacity=0.25, color="#1DB954"),
                    radar_base.mark_line(point=True, color="#1DB954"),
                ).properties(height=340, width=360),
                width="stretch",
            )
        with right:
            st.dataframe(
                dna,
                hide_index=True,
                width="stretch",
                column_config={
                    "Score": st.column_config.ProgressColumn(
                        "Score", min_value=0, max_value=100, format="%.0f"
                    )
                },
            )

    curve = discovery_curve(frame)
    if not curve.empty:
        st.caption("Discovery curve — cumulative unique tracks and artists")
        curve_base = alt.Chart(curve).encode(x=alt.X("Month:T", title="Month"))
        st.altair_chart(
            alt.layer(
                curve_base.mark_area(opacity=0.2, color="#1DB954").encode(
                    y=alt.Y("Tracks:Q", title="Unique tracks")
                ),
                curve_base.mark_line(point=True, color="#1DB954").encode(
                    y=alt.Y("Tracks:Q", title="Unique tracks")
                ),
                curve_base.mark_line(point=True, color="#b49bff").encode(
                    y=alt.Y("Artists:Q", title="Unique artists", axis=alt.Axis(orient="right"))
                ),
            ).properties(height=240),
            width="stretch",
        )

    quadrants = artist_quadrants(frame, rows, limit=60)
    if not quadrants.empty:
        st.caption("Artist loyalty map — big bubbles are artists you played most often")
        st.altair_chart(
            alt.Chart(quadrants)
            .mark_circle(opacity=0.75)
            .encode(
                x=alt.X("Months:Q", title="Months with plays"),
                y=alt.Y("Minutes:Q", title="Minutes"),
                size=alt.Size("Streams:Q", title="Streams", scale=alt.Scale(range=[30, 900])),
                color=alt.Color("Top genre:N", title=None, scale=alt.Scale(scheme="tableau10")),
                tooltip=[
                    alt.Tooltip("Artist:N"),
                    alt.Tooltip("Top genre:N"),
                    alt.Tooltip("Minutes:Q", format=",.1f"),
                    alt.Tooltip("Streams:Q", format=",.0f"),
                    alt.Tooltip("Months:Q", format=",.0f"),
                    alt.Tooltip("First:T", title="First heard"),
                    alt.Tooltip("Last:T", title="Last heard"),
                ],
            )
            .properties(height=380),
            width="stretch",
        )

    loyalty = track_loyalty_bins(frame)
    if not loyalty.empty:
        st.caption("Track loyalty — how many songs you played once vs on repeat")
        st.altair_chart(bar_chart(loyalty, "Plays", "Tracks"), width="stretch")

    fingerprint = month_fingerprint(frame, rows)
    if not fingerprint.empty:
        fingerprint["Cover"] = [
            media.get(("album", album)) for album in fingerprint["Top album"]
        ]
        fingerprint["Month"] = fingerprint["Month"].dt.strftime("%b %Y")
        fingerprint["Minutes"] = fingerprint["Minutes"].round(0)
        st.caption("Your month-by-month listening fingerprint")
        st.dataframe(
            fingerprint[
                [
                    "Cover", "Month", "Minutes", "Tracks",
                    "Top artist", "Top album", "Top genre",
                ]
            ],
            hide_index=True,
            width="stretch",
            column_config={
                "Cover": st.column_config.ImageColumn("Cover", width="small"),
                "Minutes": st.column_config.NumberColumn("Minutes", format="%.0f"),
                "Tracks": st.column_config.NumberColumn("Tracks", format="%.0f"),
            },
        )


def render_library(
    frame: pd.DataFrame,
    genres: dict[str, list[str]],
    media: dict[tuple[str, str], str],
    tz_name: str,
) -> None:
    """Show the full history as sortable, searchable track/artist/album tables."""
    st.subheader("Extended history explorer")
    st.caption(
        "Every track, artist, and album in the selected date range. Click column headers to "
        "sort, or use the controls below. Use **First heard** / **Last heard** for chronology "
        "and the rank columns for all-time order."
    )
    st.caption(
        "Spotify listening exports do not contain like/save timestamps, so there is no "
        "'first liked' date here; the available dates are first and last heard."
    )

    kind = st.radio(
        "Library view", ["Tracks", "Artists", "Albums"],
        horizontal=True, key="library_kind",
    )
    if kind == "Tracks":
        table = track_library(frame)
        search_columns = ["Track", "Artist", "Album"]
    elif kind == "Artists":
        table = artist_library(frame, genres)
        search_columns = ["Artist", "Genres", "Top track", "Top album"]
    else:
        table = album_library(frame)
        search_columns = ["Album", "Artist", "Top song"]

    if table.empty:
        st.info("No library rows in this date range.")
        return

    c1, c2, c3 = st.columns(3)
    c1.metric(f"Unique {kind.lower()}", f"{len(table):,}")
    c2.metric("Plays in view", f"{int(table['Plays'].sum()):,}")
    c3.metric("Minutes in view", f"{float(table['Minutes'].sum()):,.1f}")

    search = st.text_input(
        f"Search {kind.lower()}", "", key=f"library_search_{kind}",
        help="Matches names, artists, albums, genres, or top songs in the current view.",
    )
    max_plays = max(1, int(table["Plays"].max()))
    min_plays = st.number_input(
        "Minimum plays", min_value=1, max_value=max_plays, value=1, step=1,
        key=f"library_min_plays_{kind}",
    )
    view = table[table["Plays"] >= int(min_plays)].copy()
    term = search.strip()
    if term:
        view = view[library_search_mask(view, search_columns, term)].copy()
        suggestions = library_suggestions(view, search_columns, term)
        if suggestions:
            picked = st.selectbox(
                "Suggestions",
                ["Show all matches", *suggestions],
                key=f"library_suggestion_{kind}_{term}",
                help="Pick a suggested name to narrow the table to that exact name.",
            )
            if picked != "Show all matches":
                exact = (
                    view[search_columns]
                    .astype(str)
                    .apply(lambda column: column.eq(picked))
                    .any(axis=1)
                )
                view = view[exact].copy()

    if view.empty:
        st.info("No rows match those filters.")
        return

    sortable = [column for column in view.columns if column != "Cover"]
    default_sort = "First heard" if "First heard" in sortable else sortable[0]
    sort_column = st.selectbox(
        "Sort by", sortable,
        index=sortable.index(default_sort), key=f"library_sort_{kind}",
    )
    text_sorts = {
        "Track", "Artist", "Album", "Genres", "Top track", "Top album", "Top song",
        "First heard", "Last heard",
    }
    order = st.radio(
        "Order",
        ["Oldest / lowest first", "Newest / highest first"],
        horizontal=True,
        index=0 if sort_column in text_sorts else 1,
        key=f"library_order_{kind}",
    )
    view = view.sort_values(
        sort_column,
        ascending=order.startswith("Oldest"),
        na_position="last",
        kind="mergesort",
    ).reset_index(drop=True)

    album_map = frame.groupby("track_name", dropna=True)["album_name"].first()
    if kind == "Tracks":
        covers = [
            cover_for("track_name", name, media, album_map) for name in view["Track"]
        ]
    elif kind == "Artists":
        covers = [media.get(("artist", name)) for name in view["Artist"]]
    else:
        covers = [media.get(("album", name)) for name in view["Album"]]
    view.insert(0, "Cover", covers)

    st.caption(
        f"Showing {len(view):,} of {len(table):,} rows · "
        f"Times are shown in {tz_name.strip() or 'UTC'}."
    )
    column_config = {
        "Cover": st.column_config.ImageColumn("Cover", width="small")
    }
    for column in (
        "Plays", "Tracks", "Albums", "Full plays", "Quick skips",
        "Days heard", "Months heard", "Play rank", "Minute rank", "Discovery rank",
    ):
        if column in view.columns:
            column_config[column] = st.column_config.NumberColumn(column, format="%d")
    for column in ("Minutes", "Avg play"):
        if column in view.columns:
            column_config[column] = st.column_config.NumberColumn(column, format="%.1f")
    if "Share %" in view.columns:
        column_config["Share %"] = st.column_config.NumberColumn("Share %", format="%.1f%%")
    if "Top song %" in view.columns:
        column_config["Top song %"] = st.column_config.NumberColumn(
            "Top song %", format="%.1f%%"
        )
    st.dataframe(
        view,
        hide_index=True,
        width="stretch",
        height=620,
        column_config=column_config,
    )
    st.download_button(
        f"Download {kind.lower()} CSV",
        data=view.drop(columns=["Cover"]).to_csv(index=False).encode("utf-8-sig"),
        file_name=f"spotify_{kind.lower()}_history.csv",
        mime="text/csv",
    )


def normalize_selected_day(value: object) -> str | None:
    """Accept Vega-Lite date strings or epoch seconds/milliseconds."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.lstrip("-").isdigit():
        number = int(text)
        if abs(number) > 10_000_000_000:
            number //= 1000
        try:
            return datetime.fromtimestamp(number, tz=timezone.utc).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            return None
    return text[:10]


def render_stream_log(
    stream_frame: pd.DataFrame,
    media: dict[tuple[str, str], str],
    *,
    file_name: str,
) -> None:
    """Render a sortable stream table with artwork plus a CSV download."""
    view = stream_frame.copy()
    view["Played at"] = view["local_dt"].dt.strftime("%Y-%m-%d %H:%M")
    view["Minutes"] = view["_minutes"].round(2)
    view["Cover"] = view["album_name"].map(
        lambda album: media.get(("album", album)) if isinstance(album, str) else None
    )
    view["Artist photo"] = view["artist_name"].map(
        lambda artist: media.get(("artist", artist)) if isinstance(artist, str) else None
    )
    view = view[
        ["Cover", "Artist photo", "Played at", "track_name", "artist_name",
         "album_name", "Minutes", "source"]
    ].rename(
        columns={
            "track_name": "Track",
            "artist_name": "Artist",
            "album_name": "Album",
            "source": "Source",
        }
    )
    st.dataframe(
        view,
        hide_index=True,
        width="stretch",
        column_config={
            "Cover": st.column_config.ImageColumn("Cover", width="small"),
            "Artist photo": st.column_config.ImageColumn("Artist", width="small"),
            "Minutes": st.column_config.NumberColumn("Minutes", format="%.2f"),
        },
    )
    st.download_button(
        "Download visible rows as CSV",
        data=view.drop(columns=["Cover", "Artist photo"]).to_csv(index=False).encode("utf-8"),
        file_name=file_name,
        mime="text/csv",
    )


def render_day_detail(
    day_frame: pd.DataFrame,
    day_label: str,
    media: dict[tuple[str, str], str],
    tz_name: str,
) -> None:
    """Show everything that happened on one clicked day."""
    st.subheader(f"Day detail — {day_label}")
    if day_frame.empty:
        st.caption("No streams on this day.")
        return

    minutes = float(day_frame["_minutes"].sum())
    d1, d2, d3, d4 = st.columns(4)
    d1.metric("Streams", f"{len(day_frame):,}")
    d2.metric("Total time", f"{minutes:,.1f} min")
    d3.metric("Unique tracks", f"{day_frame['track_uri'].nunique():,}")
    d4.metric(
        "First / last play",
        f"{day_frame['local_dt'].min():%H:%M}–{day_frame['local_dt'].max():%H:%M}",
    )
    st.caption(f"Times are shown in {tz_name.strip() or 'UTC'}.")

    st.caption("Streams by hour on this day")
    hourly = (
        day_frame.groupby("hour")
        .agg(Streams=("track_name", "size"), Minutes=("_minutes", "sum"))
        .reindex(range(24), fill_value=0)
        .reset_index()
    )
    st.altair_chart(
        alt.Chart(hourly)
        .mark_bar(color="#1DB954")
        .encode(
            x=alt.X("hour:O", title="Hour"),
            y=alt.Y("Streams:Q", title="Streams"),
            tooltip=[
                alt.Tooltip("hour:O", title="Hour"),
                alt.Tooltip("Streams:Q"),
                alt.Tooltip("Minutes:Q", format=",.1f"),
            ],
        )
        .properties(height=200),
        width="stretch",
    )

    day_artists = share_table(day_frame, "artist_name", limit=8)
    day_tracks = share_table(day_frame, "track_name", limit=8)
    if not day_artists.empty:
        pie_left, pie_right = st.columns(2)
        with pie_left:
            st.caption("Artist share that day")
            st.altair_chart(donut_chart(day_artists, "artist_name"), width="stretch")
        with pie_right:
            st.caption("Track share that day")
            st.altair_chart(donut_chart(day_tracks, "track_name"), width="stretch")

    timeline = day_frame.sort_values("played_dt").copy()
    timeline["Cumulative minutes"] = timeline["_minutes"].cumsum()
    st.caption("Cumulative minutes through the day")
    st.altair_chart(
        alt.Chart(timeline)
        .mark_line(point=True, color="#1DB954")
        .encode(
            x=alt.X("played_dt:T", title="Time of day"),
            y=alt.Y("Cumulative minutes:Q", title="Minutes"),
            tooltip=[
                alt.Tooltip("played_dt:T", title="Played at"),
                alt.Tooltip("track_name:N", title="Track"),
                alt.Tooltip("artist_name:N", title="Artist"),
                alt.Tooltip("_minutes:Q", title="Minutes", format=",.1f"),
            ],
        )
        .properties(height=200),
        width="stretch",
    )

    st.divider()
    show_rankings(day_frame, "track_name", "tracks that day", media, limit=10)
    show_rankings(day_frame, "artist_name", "artists that day", media, limit=10)
    show_rankings(day_frame, "album_name", "albums that day", media, limit=10)

    st.divider()
    st.subheader("Full history for this day")
    render_stream_log(
        day_frame.sort_values("played_dt", ascending=False),
        media,
        file_name=f"spotify_streams_{day_label}.csv",
    )


st.title("🎧 Spotify listening history")
st.caption("Local stats from your SQLite database — no account, no upload, no subscription.")

date_range = st.segmented_control("Date range", RANGES, default="All time")

selected_year: int | None = None
custom_start: date | None = None
custom_end: date | None = None
if date_range == "Specific year":
    this_year = datetime.now(timezone.utc).year
    years = list(range(this_year + 1, 1999, -1))  # includes next year, e.g. 2027
    selected_year = st.selectbox(
        "Year",
        options=years,
        index=years.index(this_year),
        key="analytics_year",
    )
elif date_range == "Custom range":
    c1, c2 = st.columns(2)
    with c1:
        custom_start = st.date_input("Start date", value=date.today(), key="custom_start")
    with c2:
        custom_end = st.date_input("End date", value=date.today(), key="custom_end")

st.caption(
    "Ranges use UTC dates and apply to every analytic; data refreshes automatically every minute."
)

with st.expander("More filters", expanded=False):
    f1, f2, f3, f4 = st.columns(4)
    with f1:
        db_path = st.text_input("Database path", value=str(DB_PATH))
    with f2:
        source_filter = st.selectbox("Source", ("All", "api", "extended_history"))
    with f3:
        tz_name = st.text_input(
            "Timezone (IANA)", value="UTC",
            help="e.g. UTC, America/New_York, Asia/Kolkata",
        )
    with f4:
        recent_rows = st.slider(
            "Recent log rows", min_value=25, max_value=500, value=100, step=25
        )


@st.fragment(run_every="1m")
def render_stats() -> None:
    now = datetime.now(timezone.utc)
    try:
        start_iso, end_iso = date_range_bounds(
            date_range,
            now,
            year=int(selected_year) if selected_year is not None else None,
            custom_start=custom_start,
            custom_end=custom_end,
        )
    except ValueError as exc:
        st.warning(str(exc))
        st.stop()

    fingerprint = db_fingerprint(db_path)
    df = load_streams(db_path, start_iso, end_iso, fingerprint)
    media = load_artwork(db_path, fingerprint)
    genres = load_genres(db_path, fingerprint)
    if start_iso or end_iso:
        st.caption(f"UTC bounds: {start_iso or 'beginning'} → {end_iso or 'now'}")
    if df.empty:
        st.info(
            "No streams found. Run `python setup_auth.py`, then `python poll_recent.py` "
            "(and `python import_extended_history.py data` for your GDPR export), "
            "or adjust the filters/database path in 'More filters' above."
        )
        st.stop()

    if source_filter != "All":
        df = df[df["source"] == source_filter].copy()
    if df.empty:
        st.info(f"No rows from source '{source_filter}' in this date range.")
        st.stop()

    try:
        tz = ZoneInfo(tz_name.strip() or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        st.warning(f"Unknown timezone '{tz_name}'; showing UTC.")
        tz = ZoneInfo("UTC")

    frame = df.copy()
    frame["played_dt"] = pd.to_datetime(frame["played_at"], utc=True, errors="coerce")
    frame["local_dt"] = frame["played_dt"].dt.tz_convert(tz)
    frame["day_date"] = frame["local_dt"].dt.strftime("%Y-%m-%d")
    frame["hour"] = frame["local_dt"].dt.hour
    frame["day"] = pd.Categorical(
        frame["local_dt"].dt.day_name(), categories=DAY_ORDER, ordered=True
    )
    frame["_minutes"] = pd.to_numeric(frame["ms_played"], errors="coerce").fillna(0) / 60_000

    total_minutes = float(frame["_minutes"].sum())
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Streams", f"{len(frame):,}")
    m2.metric("Total listening", f"{total_minutes / 60:,.1f} h")
    m3.metric("Total minutes", f"{total_minutes:,.0f} min")
    m4.metric("Unique tracks", f"{frame['track_uri'].nunique():,}")
    st.caption(
        "Times are shown in "
        f"{tz_name.strip() or 'UTC'}. API rows store the track duration as ms_played; "
        "imported history stores the actual time listened."
    )
    if count_streams(db_path) < 100:
        st.info(
            "Only a few streams are stored so far. The 30-minute poller keeps adding new "
            "plays, and importing your Extended Streaming History will fill the longer ranges.",
            icon="ℹ️",
        )

    tabs = st.tabs(
        [
            "Tracks", "Artists", "Albums", "History explorer", "Wrapped", "Genres",
            "Deep cuts", "Activity clock", "Activity patterns", "Recent streams",
            "Data info",
        ]
    )
    (
        tracks_tab, artists_tab, albums_tab, library_tab, wrapped_tab, genres_tab,
        deep_tab, activity_tab, patterns_tab, recent_tab, info_tab,
    ) = tabs
    with tracks_tab:
        show_rankings(frame, "track_name", "tracks", media)
    with artists_tab:
        show_rankings(frame, "artist_name", "artists", media)
    with albums_tab:
        show_albums(frame, media)
    with library_tab:
        render_library(frame, genres, media, tz_name)

    with wrapped_tab:
        render_wrapped(frame, media, tz_name)
    with genres_tab:
        render_genres(frame, genres)
    with deep_tab:
        render_deep_cuts(frame, genres, media)

    with activity_tab:
        st.subheader("Listening activity")
        hourly = (
            frame.groupby("hour").size().reindex(range(24), fill_value=0)
            .rename("Streams").reset_index()
        )
        daily_names = (
            frame.groupby("day", observed=True).size().rename("Streams").reset_index()
        )
        left, right = st.columns(2)
        with left:
            st.caption("Streams by hour of day")
            st.altair_chart(
                alt.Chart(hourly).mark_bar(color="#1DB954").encode(
                    x=alt.X("hour:O", title="Hour"), y=alt.Y("Streams:Q")
                ).properties(height=240),
                width="stretch",
            )
        with right:
            st.caption("Streams by day of week")
            st.altair_chart(
                alt.Chart(daily_names).mark_bar(color="#1DB954").encode(
                    x=alt.X("day:N", sort=DAY_ORDER, title=None), y=alt.Y("Streams:Q")
                ).properties(height=240),
                width="stretch",
            )

        st.caption("Streaming heatmap (day × hour)")
        heatmap = (
            frame.groupby(["day", "hour"], observed=True).size().reset_index(name="Streams")
        )
        st.altair_chart(
            alt.Chart(heatmap).mark_rect().encode(
                x=alt.X("hour:O", title="Hour of day"),
                y=alt.Y("day:N", sort=DAY_ORDER, title=None),
                color=alt.Color("Streams:Q", scale=alt.Scale(scheme="greens")),
                tooltip=[
                    alt.Tooltip("day:N"),
                    alt.Tooltip("hour:O"),
                    alt.Tooltip("Streams:Q"),
                ],
            ).properties(height=280),
            width="stretch",
        )

        by_day = (
            frame.groupby("day_date")["_minutes"].sum().reset_index(name="Minutes")
            .sort_values("day_date")
        )
        st.caption("Minutes listened per day — click a point to inspect that day below")
        day_pick = alt.selection_point(
            name="day_pick", fields=["day_date"], on="click", empty=False
        )
        minutes_chart = (
            alt.Chart(by_day)
            .mark_line(point=True, color="#1DB954")
            .encode(
                x=alt.X("day_date:T", title="Day"),
                y=alt.Y("Minutes:Q", title="Minutes"),
                tooltip=[
                    alt.Tooltip("day_date:T", title="Day"),
                    alt.Tooltip("Minutes:Q", format=",.1f"),
                ],
            )
            .add_params(day_pick)
            .properties(height=240)
        )
        day_event = st.altair_chart(
            minutes_chart,
            width="stretch",
            on_select="rerun",
            selection_mode="day_pick",
        )
        picked = (
            day_event.selection.get("day_pick", [])
            if hasattr(day_event, "selection")
            else []
        )
        selected_day = None
        for point in picked:
            value = point.get("day_date") if hasattr(point, "get") else None
            selected_day = normalize_selected_day(value)
            if selected_day:
                break
        if selected_day:
            render_day_detail(
                frame[frame["day_date"] == selected_day],
                selected_day,
                media,
                tz_name,
            )

    with patterns_tab:
        render_activity_patterns(frame, tz_name)

    with recent_tab:
        st.subheader("Recent stream log")
        recent = frame.sort_values("played_dt", ascending=False).head(recent_rows).copy()
        render_stream_log(recent, media, file_name="spotify_streams.csv")

    with info_tab:
        st.subheader("Data info")
        st.write(f"**Database:** `{db_path}`")
        st.write(
            f"**Rows in view:** {len(frame):,} · "
            f"**Earliest:** {frame['played_at'].min()} · "
            f"**Latest:** {frame['played_at'].max()}"
        )
        source_counts = (
            frame["source"].value_counts().rename_axis("Source").reset_index(name="Streams")
        )
        st.dataframe(source_counts, hide_index=True, width="stretch")
        st.caption(
            "Deduplication key: (played_at, track_uri). Overlapping plays from the API "
            "and Extended Streaming History appear only once."
        )

    with st.expander("Recent covers", expanded=False):
        recent_covers: list = []
        seen_albums: set[str] = set()
        for _, row in frame.iterrows():
            album = row["album_name"]
            if not isinstance(album, str) or album in seen_albums:
                continue
            url = media.get(("album", album))
            if url:
                seen_albums.add(album)
                recent_covers.append((row["track_name"], url))
            if len(recent_covers) == 6:
                break
        if recent_covers:
            cover_columns = st.columns(len(recent_covers))
            for column, (title, url) in zip(cover_columns, recent_covers):
                column.image(url, width=110, caption=title)
        else:
            st.caption("No cached covers for this date range yet.")


render_stats()
