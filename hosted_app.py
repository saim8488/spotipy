"""Streamlit front-end for the hosted, friends-only Spotify history app.

Run locally with:
    streamlit run hosted_app.py

All secrets come from the environment (see .env.hosted.example). For local runs
a `.env.hosted` file is loaded if present; hosted dashboards should set the same
variables directly. The database schema is created on first use.
"""

from __future__ import annotations

import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import altair as alt
import pandas as pd
import streamlit as st
from dotenv import load_dotenv
from sqlalchemy import select
from streamlit_cookies_controller import CookieController

from hosted.crypto import TokenCipher
from hosted.db import init_db, make_engine, make_session_factory, session_scope
from hosted.importer import ImportFailure, import_archive
from hosted.models import ImportJob, SpotifyAccount, User
from hosted.oauth import (
    OAuthError,
    build_authorize_url,
    exchange_code,
    fetch_profile,
    generate_pkce,
)
from hosted.repository import (
    count_streams,
    delete_user,
    get_or_create_user,
    latest_played_at,
    load_streams_frame,
    save_refresh_token,
)
from hosted.sessions import (
    SESSION_COOKIE,
    create_oauth_state,
    create_session,
    read_oauth_state,
    read_session,
)
from hosted.settings import Settings, SettingsError
from hosted.spotify_sync import SyncResult, sync_recent_plays
from hosted.ui import (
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

RANGE_CHOICES = ["All time", "Last 7 days", "Last 30 days", "Last 90 days", "This year", "Custom"]
SYNC_MIN_INTERVAL_SECONDS = 10 * 60
MAX_UPLOAD_MB = 300
IMPORT_HISTORY_ROWS = 10


# -- cached resources -------------------------------------------------------


@st.cache_resource(show_spinner=False)
def get_settings() -> Settings:
    # Local convenience only: real deployments set environment variables.
    load_dotenv(".env.hosted", override=False)
    return Settings.from_env()


@st.cache_resource(show_spinner=False)
def get_engine(database_url: str):
    engine = make_engine(database_url)
    init_db(engine)
    return engine


@st.cache_resource(show_spinner=False)
def get_factory(database_url: str):
    return make_session_factory(get_engine(database_url))


@st.cache_resource(show_spinner=False)
def get_cipher(token_key: str) -> TokenCipher:
    return TokenCipher(token_key)


@st.cache_data(ttl=120, show_spinner=False)
def load_frame(database_url: str, user_id: int, fingerprint: tuple[object, ...]) -> pd.DataFrame:
    """Read one user's streams through a short-lived engine, cached per change."""
    engine = make_engine(database_url)
    try:
        init_db(engine)
        factory = make_session_factory(engine)
        with session_scope(factory) as session:
            return load_streams_frame(session, user_id)
    finally:
        engine.dispose()


# -- auth -------------------------------------------------------------------


def login_url(settings: Settings) -> str:
    verifier, challenge = generate_pkce()
    state = create_oauth_state(settings.session_secret, code_verifier=verifier)
    return build_authorize_url(
        settings,
        state=state,
        code_challenge=challenge,
        show_dialog=False,
    )


def handle_oauth_callback(settings: Settings, factory, cipher: TokenCipher, controller: CookieController) -> bool:
    """Finish a Spotify redirect. Returns True when a rerun is needed.

    Register the app root as the Spotify redirect URI, not ``/callback``:
    Streamlit serves its runtime from ``_stcore/`` relative to the page path, so a
    subpath such as ``/callback`` returns a blank page instead of the app.
    """
    params = st.query_params
    error = params.get("error")
    if error:
        st.session_state["auth_error"] = f"Spotify login was cancelled or failed: {error}"
        st.query_params.clear()
        return True

    code = params.get("code")
    if not code:
        return False

    state = read_oauth_state(params.get("state"), settings.session_secret)
    if state is None:
        st.session_state["auth_error"] = "That login link expired. Please try again."
        st.query_params.clear()
        return True

    try:
        tokens = exchange_code(settings, code=code, code_verifier=state[0])
        profile = fetch_profile(tokens.access_token)
    except OAuthError as exc:
        st.session_state["auth_error"] = f"Could not finish Spotify login: {exc}"
        st.query_params.clear()
        return True

    with session_scope(factory) as session:
        user = get_or_create_user(
            session,
            profile.spotify_user_id,
            display_name=profile.display_name,
            email=profile.email,
            avatar_url=profile.avatar_url,
        )
        if tokens.refresh_token:
            save_refresh_token(
                session,
                user.id,
                cipher,
                tokens.refresh_token,
                scopes=tokens.scope,
                token_type=tokens.token_type,
            )
        user_id = user.id

    token = create_session(
        user_id,
        settings.session_secret,
        ttl_seconds=settings.session_ttl_seconds,
    )
    controller.set(
        SESSION_COOKIE,
        token,
        secure=settings.cookie_secure,
        same_site="lax",
        max_age=float(settings.session_ttl_seconds),
    )
    st.session_state["authenticated_user_id"] = user_id
    st.query_params.clear()
    st.session_state["flash"] = (
        f"Linked as {profile.display_name or profile.spotify_user_id}."
    )
    return True


def current_user_id(settings: Settings, controller: CookieController) -> int | None:
    token = controller.get(SESSION_COOKIE)
    user_id = read_session(token, settings.session_secret)
    if token and user_id is None:
        # Expired or signed with an old secret.
        controller.remove(SESSION_COOKIE)
        st.session_state.pop("authenticated_user_id", None)
        return None
    if user_id is None:
        fallback = st.session_state.get("authenticated_user_id")
        if isinstance(fallback, int) and fallback > 0:
            return fallback
    else:
        st.session_state["authenticated_user_id"] = user_id
    return user_id


def render_login(settings: Settings) -> None:
    st.title("🎧 Spotify listening history")
    st.caption("A private dashboard for a few friends.")
    error = st.session_state.pop("auth_error", None)
    if error:
        st.error(error)

    st.markdown(
        "Link your Spotify account to see your listening stats. "
        "You can upload Spotify's Extended Streaming History afterwards for the full timeline."
    )
    st.link_button("Link Spotify", login_url(settings), type="primary")

    with st.expander("What gets stored?"):
        st.markdown(
            "- Your Spotify profile name and id, so the dashboard knows who you are.\n"
            "- An encrypted refresh token, used to read your last 50 plays. "
            "It never leaves the server and is not visible to other users.\n"
            "- The listening history you upload, visible only to your account.\n"
            "- A signed session cookie so you stay logged in. It contains no Spotify token."
        )
    st.caption(
        "Spotify limits this app to five accounts, and each one must be added to its "
        "allowlist by the owner first."
    )


# -- sidebar ----------------------------------------------------------------


def local_zone_label(default: str) -> str:
    return default if default else "UTC"


def choose_date_range(choice: str, today: date) -> tuple[date | None, date | None]:
    if choice == "Last 7 days":
        return today - timedelta(days=6), today
    if choice == "Last 30 days":
        return today - timedelta(days=29), today
    if choice == "Last 90 days":
        return today - timedelta(days=89), today
    if choice == "This year":
        return date(today.year, 1, 1), today
    return None, None


def render_sidebar(
    *,
    display_name: str,
    spotify_id: str,
    avatar_url: str | None,
    last_synced: datetime | None,
) -> tuple[str, str, date | None, date | None, bool]:
    """Return timezone, range choice, dates and whether to force a sync."""
    st.sidebar.header(display_name or spotify_id)
    if avatar_url:
        st.sidebar.image(avatar_url, width=64)
    st.sidebar.caption(f"Spotify id: {spotify_id}")

    try:
        browser_tz = st.context.timezone or "UTC"
    except Exception:  # noqa: BLE001 - older/embedded contexts may not have it
        browser_tz = "UTC"
    tz_name = st.sidebar.text_input(
        "Timezone",
        value=local_zone_label(browser_tz),
        help="IANA name such as Europe/London or Asia/Kolkata. Unknown names fall back to UTC.",
        key="tz_name",
    )
    choice = st.sidebar.selectbox("Date range", RANGE_CHOICES, index=0, key="range_choice")
    zone = resolve_timezone(tz_name)
    synced_label = format_moment(last_synced, zone)
    if synced_label:
        st.sidebar.caption(f"Last recent-play sync: {synced_label}")
    today = datetime.now(zone).date()
    start, end = choose_date_range(choice, today)
    if choice == "Custom":
        picked = st.sidebar.date_input(
            "Custom range",
            value=(today - timedelta(days=29), today),
            max_value=today,
            key="custom_range",
        )
        if isinstance(picked, (tuple, list)) and len(picked) == 2:
            start, end = picked
        elif isinstance(picked, date):
            start, end = picked, picked

    force_sync = st.sidebar.button("Sync now", help="Fetch your latest 50 plays.")
    st.sidebar.divider()
    if st.sidebar.button("Log out"):
        st.session_state["logout_requested"] = True
    return str(zone), choice, start, end, force_sync


def format_moment(value: datetime | None, zone: ZoneInfo) -> str | None:
    if value is None:
        return None
    moment = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    return moment.astimezone(zone).strftime("%Y-%m-%d %H:%M")


# -- pages ------------------------------------------------------------------


def render_overview(frame: pd.DataFrame) -> None:
    metrics = summary_metrics(frame)
    columns = st.columns(5)
    columns[0].metric("Streams", f"{metrics['streams']:,}")
    columns[1].metric("Listening", f"{metrics['hours']:,.1f} h")
    columns[2].metric("Tracks", f"{metrics['tracks']:,}")
    columns[3].metric("Artists", f"{metrics['artists']:,}")
    columns[4].metric("Active days", f"{metrics['active_days']:,}")

    if frame.empty:
        st.info(
            "No plays in this range. Upload your Spotify export in the **Import** tab, "
            "or widen the date range."
        )
        return

    st.caption(
        f"{metrics['first_day']} → {metrics['last_day']}. "
        "API rows use the track's full duration; imported history uses the real time listened."
    )

    left, right = st.columns([3, 2])
    monthly = monthly_table(frame)
    with left:
        st.subheader("Listening by month")
        chart = (
            alt.Chart(monthly)
            .mark_bar(cornerRadiusTopLeft=3, cornerRadiusTopRight=3, color="#1db954")
            .encode(
                x=alt.X("Month:T", title=None),
                y=alt.Y("Minutes:Q", title="Minutes"),
                tooltip=[
                    alt.Tooltip("Month:T", title="Month"),
                    alt.Tooltip("Minutes:Q", format=",.0f"),
                    alt.Tooltip("Streams:Q", format=","),
                    alt.Tooltip("Tracks:Q", format=","),
                ],
            )
            .properties(height=280)
        )
        st.altair_chart(chart, width="stretch")

    with right:
        st.subheader("Activity by hour")
        hours = hourly_table(frame)
        chart = (
            alt.Chart(hours)
            .mark_bar(color="#1db954")
            .encode(
                x=alt.X("Hour:O", title="Local hour"),
                y=alt.Y("Minutes:Q", title="Minutes"),
                tooltip=[
                    alt.Tooltip("Hour:O", title="Hour"),
                    alt.Tooltip("Minutes:Q", format=",.0f"),
                    alt.Tooltip("Streams:Q", format=","),
                ],
            )
            .properties(height=280)
        )
        st.altair_chart(chart, width="stretch")

    left, right = st.columns(2)
    with left:
        st.subheader("Top artists")
        st.dataframe(
            top_table(frame, "artist_name", limit=10),
            hide_index=True,
            width="stretch",
        )
    with right:
        st.subheader("Top tracks")
        st.dataframe(
            top_table(frame, "track_name", limit=10),
            hide_index=True,
            width="stretch",
        )

    st.subheader("Top albums")
    st.dataframe(
        top_table(frame, "album_name", limit=10), hide_index=True, width="stretch"
    )

    with st.expander("Daily listening"):
        daily = daily_table(frame)
        chart = (
            alt.Chart(daily)
            .mark_area(opacity=0.5, color="#1db954")
            .encode(
                x=alt.X("Day:T", title=None),
                y=alt.Y("Minutes:Q", title="Minutes"),
                tooltip=[
                    alt.Tooltip("Day:T", title="Day"),
                    alt.Tooltip("Minutes:Q", format=",.0f"),
                ],
            )
            .properties(height=220)
        )
        st.altair_chart(chart, width="stretch")


def render_history(frame: pd.DataFrame) -> None:
    st.subheader("Full history")
    query = st.text_input(
        "Search track, artist or album",
        placeholder="Type part of a name…",
        key="history_search",
    )
    limit = st.selectbox("Rows to show", [500, 2_000, 5_000, 10_000], index=1)
    result = search_frame(frame, query, limit=limit)
    st.caption(f"{len(result):,} of {len(frame):,} streams in the selected range")
    view = history_view(result)
    st.dataframe(view, hide_index=True, width="stretch", height=520)
    st.download_button(
        "Download these rows as CSV",
        data=view.to_csv(index=False).encode("utf-8"),
        file_name="spotify-history.csv",
        mime="text/csv",
        disabled=view.empty,
    )


def render_import(factory, user_id: int, zone: ZoneInfo) -> None:
    st.subheader("Upload your Spotify export")
    st.markdown(
        "Open [Spotify's privacy page](https://www.spotify.com/account/privacy/), "
        "request **Extended streaming history**, wait for the email (usually a few days), "
        "then upload the ZIP here. Re-uploading is safe: duplicates are ignored and real "
        "durations replace API estimates."
    )

    uploaded = st.file_uploader(
        "Spotify export (.zip) or a single StreamingHistory .json file",
        type=["zip", "json"],
        key="export_upload",
    )
    if uploaded is not None:
        size_mb = uploaded.size / (1024 * 1024)
        st.caption(f"{uploaded.name} · {size_mb:,.1f} MB")
        if st.button("Import this export", type="primary", key="import_button"):
            if uploaded.size > MAX_UPLOAD_MB * 1024 * 1024:
                st.error(f"That file is larger than {MAX_UPLOAD_MB} MB.")
            else:
                with st.spinner("Reading the archive and writing plays…"):
                    try:
                        with tempfile.TemporaryDirectory() as tmp:
                            suffix = Path(uploaded.name).suffix or ".zip"
                            path = Path(tmp) / f"upload{suffix}"
                            path.write_bytes(uploaded.getvalue())
                            with session_scope(factory) as session:
                                job, report = import_archive(
                                    session,
                                    user_id,
                                    path,
                                    filename=uploaded.name,
                                )
                    except ImportFailure as exc:
                        st.error(str(exc))
                    except Exception as exc:  # noqa: BLE001 - keep the app alive
                        st.error(f"Import failed unexpectedly: {exc}")
                    else:
                        if report.status == "complete":
                            st.success(
                                f"Imported {report.rows_written:,} new plays from "
                                f"{report.files_imported} file(s)."
                            )
                        elif report.status == "partial":
                            st.warning(
                                f"Imported {report.rows_written:,} plays, but some files "
                                "could not be read."
                            )
                        else:
                            st.error(report.error or "Nothing could be imported.")
                        columns = st.columns(3)
                        columns[0].metric("Rows written", f"{report.rows_written:,}")
                        columns[1].metric("Duplicates ignored", f"{report.duplicates:,}")
                        columns[2].metric(
                            "Files skipped", f"{report.skipped_files:,}"
                        )
                        for warning in report.warnings:
                            st.caption(f"⚠️ {warning}")
                        st.cache_data.clear()

    st.divider()
    st.subheader("Import history")
    with session_scope(factory) as session:
        jobs = session.scalars(
            select(ImportJob)
            .where(ImportJob.user_id == user_id)
            .order_by(ImportJob.created_at.desc())
            .limit(IMPORT_HISTORY_ROWS)
        ).all()
        rows = [
            {
                "When": format_moment(job.created_at, zone),
                "File": job.filename,
                "Status": job.status,
                "Read": job.rows_read,
                "Written": job.rows_written,
                "Duplicates": job.duplicates,
                "Error": job.error,
            }
            for job in jobs
        ]
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    else:
        st.caption("No imports yet.")


def render_account(
    *,
    factory,
    cipher: TokenCipher,
    user_id: int,
    spotify_id: str,
    display_name: str | None,
    email: str | None,
    created_at: datetime | None,
    last_synced: datetime | None,
    zone: ZoneInfo,
    controller: CookieController,
) -> None:
    st.subheader("Your account")
    st.write(f"**Spotify id:** `{spotify_id}`")
    if display_name:
        st.write(f"**Display name:** {display_name}")
    if email:
        st.write(f"**Email:** {email}")
    if created_at:
        st.write(f"**Linked:** {format_moment(created_at, zone)}")
    if last_synced:
        st.write(f"**Last recent-play sync:** {format_moment(last_synced, zone)}")
    else:
        st.write("**Last recent-play sync:** never")

    st.caption(
        "The refresh token is encrypted with a key that only the server has. "
        "Your streams are matched to your user id and are never shown to other accounts."
    )

    st.divider()
    st.subheader("Unlink Spotify")
    st.caption(
        "Removes the stored token and stops recent-play sync. Your uploaded history stays "
        "until you delete the account below."
    )
    if st.button("Unlink Spotify", key="unlink_button"):
        with session_scope(factory) as session:
            save_refresh_token(session, user_id, cipher, None)
        st.success("Spotify unlinked. Link it again from the login screen when you want.")
        st.rerun()

    st.divider()
    st.subheader("Delete everything")
    st.warning(
        "This permanently deletes your profile row, Spotify token, imported history and "
        "import log. Shared track names (with no user attached) remain in the database."
    )
    confirmed = st.checkbox(
        "I understand this cannot be undone", key="delete_confirm"
    )
    if st.button(
        "Delete my account and data",
        type="primary",
        disabled=not confirmed,
        key="delete_button",
    ):
        with session_scope(factory) as session:
            delete_user(session, user_id)
        controller.remove(SESSION_COOKIE)
        st.session_state.pop("authenticated_user_id", None)
        st.cache_data.clear()
        st.rerun()


# -- main -------------------------------------------------------------------


def main() -> None:
    st.set_page_config(
        page_title="Spotify Listening History",
        page_icon="🎧",
        layout="wide",
    )

    try:
        settings = get_settings()
    except SettingsError as exc:
        st.error("This app is not configured yet.")
        st.code(str(exc))
        st.stop()

    factory = get_factory(settings.database_url)
    cipher = get_cipher(settings.token_key)
    controller = CookieController()

    if handle_oauth_callback(settings, factory, cipher, controller):
        st.rerun()

    user_id = current_user_id(settings, controller)
    if user_id is None:
        render_login(settings)
        return

    with session_scope(factory) as session:
        user = session.get(User, user_id)
        if user is None:
            controller.remove(SESSION_COOKIE)
            st.session_state.pop("authenticated_user_id", None)
            st.session_state["auth_error"] = "That account no longer exists."
            st.rerun()
        account = session.get(SpotifyAccount, user_id)
        profile = {
            "spotify_id": user.spotify_user_id,
            "display_name": user.display_name,
            "email": user.email,
            "avatar_url": user.avatar_url,
            "created_at": user.created_at,
            "has_token": bool(account and account.refresh_token),
            "last_synced": account.last_synced_at if account else None,
        }

    if st.session_state.pop("logout_requested", False):
        controller.remove(SESSION_COOKIE)
        st.session_state.pop("authenticated_user_id", None)
        st.query_params.clear()
        st.rerun()

    zone_name, range_choice, start, end, force_sync = render_sidebar(
        display_name=profile["display_name"] or profile["spotify_id"],
        spotify_id=profile["spotify_id"],
        avatar_url=profile["avatar_url"],
        last_synced=profile["last_synced"],
    )
    zone = resolve_timezone(zone_name)

    sync_result: SyncResult | None = None
    if profile["has_token"] or force_sync:
        try:
            with session_scope(factory) as session:
                sync_result = sync_recent_plays(
                    session,
                    user_id,
                    settings,
                    cipher,
                    min_interval_seconds=SYNC_MIN_INTERVAL_SECONDS,
                    force=force_sync,
                )
        except Exception as exc:  # noqa: BLE001 - never break the dashboard
            st.warning(f"Recent-play sync failed: {exc}")

    flash = st.session_state.pop("flash", None)
    if flash:
        st.success(flash)
    if sync_result and sync_result.status == "failed":
        st.warning(f"Could not fetch recent plays: {sync_result.error}")
    if sync_result and sync_result.status == "reconnect":
        st.info("Spotify is not linked. Use **Reconnect Spotify** in the sidebar.")

    st.title("Your listening history")
    if start or end:
        st.caption(
            f"Showing {start or 'the beginning'} → {end or 'today'} "
            f"({zone_name})."
        )
    else:
        st.caption(f"Showing everything ({zone_name}).")

    if sync_result and sync_result.status == "skipped" and profile["last_synced"]:
        st.caption("Recent plays are up to date (checked within the last 10 minutes).")

    with session_scope(factory) as session:
        fingerprint = (count_streams(session, user_id), latest_played_at(session, user_id))
    raw = load_frame(settings.database_url, user_id, fingerprint)
    frame = filter_by_dates(prepare_frame(raw, zone_name), start, end)

    overview, history, import_tab, account = st.tabs(
        ["Overview", "History", "Import", "Account"]
    )
    with overview:
        render_overview(frame)
    with history:
        render_history(frame)
    with import_tab:
        render_import(factory, user_id, zone)
    with account:
        render_account(
            factory=factory,
            cipher=cipher,
            user_id=user_id,
            spotify_id=profile["spotify_id"],
            display_name=profile["display_name"],
            email=profile["email"],
            created_at=profile["created_at"],
            last_synced=profile["last_synced"],
            zone=zone,
            controller=controller,
        )

    if sync_result and sync_result.status == "reconnect":
        verifier_url = login_url(settings)
        st.sidebar.link_button("Reconnect Spotify", verifier_url, width="stretch")


if __name__ == "__main__":
    main()
