"""Per-user data access for the hosted app.

Everything takes an explicit :class:`~sqlalchemy.orm.Session`, so the web layer
owns transaction boundaries and tests can run against in-memory SQLite.
"""

from __future__ import annotations

from typing import Any, Iterable, Sequence

import pandas as pd
from sqlalchemy import and_, delete, func, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from spotify_history.utils import chunks

from .crypto import TokenCipher
from .models import ImportJob, SpotifyAccount, Stream, Track, User, utcnow

STREAM_COLUMNS = (
    "played_at",
    "track_uri",
    "track_name",
    "artist_name",
    "album_name",
    "ms_played",
    "source",
)

# (played_at, track_uri, track_name, artist_name, album_name, ms_played, source)
StreamRow = tuple[str, str, str | None, str | None, str | None, int, str]


def _insert_for(session: Session, model: type) -> Any:
    """Dialect-specific INSERT so ON CONFLICT works on SQLite and Postgres."""
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        return postgresql_insert(model)
    if dialect == "sqlite":
        return sqlite_insert(model)
    raise RuntimeError(f"Unsupported database dialect: {dialect}")


# -- users -----------------------------------------------------------------


def get_user(session: Session, spotify_user_id: str) -> User | None:
    return session.scalar(select(User).where(User.spotify_user_id == spotify_user_id))


def get_or_create_user(
    session: Session,
    spotify_user_id: str,
    *,
    display_name: str | None = None,
    email: str | None = None,
    avatar_url: str | None = None,
) -> User:
    """Find a user by Spotify ID, refreshing their public profile fields."""
    user = get_user(session, spotify_user_id)
    if user is None:
        user = User(
            spotify_user_id=spotify_user_id,
            display_name=display_name,
            email=email,
            avatar_url=avatar_url,
        )
        session.add(user)
        session.flush()
        return user

    changed = False
    for field, value in (
        ("display_name", display_name),
        ("email", email),
        ("avatar_url", avatar_url),
    ):
        if value is not None and getattr(user, field) != value:
            setattr(user, field, value)
            changed = True
    if changed:
        user.updated_at = utcnow()
        session.flush()
    return user


def delete_user(session: Session, user_id: int) -> bool:
    """Hard-delete a user and every row that belongs to them."""
    session.execute(delete(Stream).where(Stream.user_id == user_id))
    session.execute(delete(ImportJob).where(ImportJob.user_id == user_id))
    session.execute(delete(SpotifyAccount).where(SpotifyAccount.user_id == user_id))
    result = session.execute(delete(User).where(User.id == user_id))
    return bool(result.rowcount)


# -- tokens -----------------------------------------------------------------


def save_refresh_token(
    session: Session,
    user_id: int,
    cipher: TokenCipher,
    refresh_token: str | None,
    *,
    scopes: str | None = None,
    token_type: str | None = "Bearer",
) -> SpotifyAccount:
    """Encrypt and store a refresh token, replacing any previous one."""
    account = session.get(SpotifyAccount, user_id)
    if account is None:
        account = SpotifyAccount(user_id=user_id)
        session.add(account)
    account.refresh_token = cipher.encrypt(refresh_token)
    account.scopes = scopes
    account.token_type = token_type
    account.updated_at = utcnow()
    session.flush()
    return account


def load_refresh_token(
    session: Session, user_id: int, cipher: TokenCipher
) -> str | None:
    account = session.get(SpotifyAccount, user_id)
    if account is None or not account.refresh_token:
        return None
    return cipher.decrypt(account.refresh_token)


# -- streams ----------------------------------------------------------------


def _prepare_rows(rows: Iterable[StreamRow]) -> list[StreamRow]:
    """Coerce values and deduplicate on (played_at, uri), preferring history."""
    chosen: dict[tuple[str, str], StreamRow] = {}
    for played_at, uri, name, artist, album, ms, source in rows:
        if not played_at or not uri:
            continue
        if source not in {"api", "extended_history"}:
            raise ValueError(f"Unknown stream source: {source!r}")
        try:
            duration = max(0, int(float(ms or 0)))
        except (TypeError, ValueError):
            duration = 0
        row: StreamRow = (
            str(played_at),
            str(uri),
            name,
            artist,
            album,
            duration,
            source,
        )
        key = (row[0], row[1])
        previous = chosen.get(key)
        # A real export always beats a duration guessed from the API.
        if previous is None or (
            previous[6] == "api" and row[6] == "extended_history"
        ):
            chosen[key] = row
    return list(chosen.values())


def _ensure_tracks(session: Session, rows: Sequence[StreamRow]) -> dict[str, int]:
    """Insert missing track metadata and return a uri -> id map for the batch."""
    uris = {row[1] for row in rows}
    existing = {
        uri: track_id
        for uri, track_id in session.execute(
            select(Track.uri, Track.id).where(Track.uri.in_(uris))
        ).all()
    }
    missing = uris - existing.keys()
    if not missing:
        return existing

    payload: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        uri = row[1]
        if uri in missing and uri not in seen:
            seen.add(uri)
            payload.append(
                {
                    "uri": uri,
                    "name": row[2],
                    "artist_name": row[3],
                    "album_name": row[4],
                    "updated_at": utcnow(),
                }
            )
    stmt = _insert_for(session, Track).values(payload)
    session.execute(
        stmt.on_conflict_do_nothing(index_elements=[Track.uri])
    )
    existing.update(
        {
            uri: track_id
            for uri, track_id in session.execute(
                select(Track.uri, Track.id).where(Track.uri.in_(missing))
            ).all()
        }
    )
    return existing


def upsert_streams(
    session: Session,
    user_id: int,
    rows: Iterable[StreamRow],
    *,
    prefer_extended: bool = True,
    chunk_size: int = 5000,
) -> dict[str, int]:
    """Insert plays, ignoring duplicates and upgrading API rows with real times.

    Returns counts for the import report. ``written`` is what the database
    reported as inserted or updated; it can be lower than ``prepared`` because
    overlapping exports repeat the same (user, played_at, track) keys.
    """
    prepared = _prepare_rows(rows)
    if not prepared:
        return {"prepared": 0, "written": 0, "tracks_created": 0}

    before = session.scalar(select(func.count()).select_from(Track)) or 0
    index = _ensure_tracks(session, prepared)
    after = session.scalar(select(func.count()).select_from(Track)) or 0

    written = 0
    for batch in chunks(prepared, chunk_size):
        values = [
            {
                "user_id": user_id,
                "track_id": index[row[1]],
                "played_at": row[0],
                "ms_played": row[5],
                "source": row[6],
            }
            for row in batch
        ]
        stmt = _insert_for(session, Stream).values(values)
        if prefer_extended:
            updated = stmt.on_conflict_do_update(
                index_elements=[Stream.user_id, Stream.played_at, Stream.track_id],
                set_={
                    "ms_played": stmt.excluded.ms_played,
                    "source": stmt.excluded.source,
                },
                # Only a real export may replace an API estimate, and only in
                # that direction. Re-importing API rows stays a no-op.
                where=and_(
                    Stream.source == "api",
                    stmt.excluded.source == "extended_history",
                ),
            )
        else:
            updated = stmt.on_conflict_do_nothing(
                index_elements=[Stream.user_id, Stream.played_at, Stream.track_id]
            )
        result = session.execute(updated)
        written += max(int(result.rowcount or 0), 0)

    return {
        "prepared": len(prepared),
        "written": written,
        "tracks_created": max(after - before, 0),
    }


def load_streams_frame(
    session: Session,
    user_id: int,
    start_iso: str | None = None,
    end_iso: str | None = None,
) -> pd.DataFrame:
    """Return one user's plays in the same shape as the local ``streams`` table."""
    stmt = (
        select(
            Stream.played_at,
            Track.uri.label("track_uri"),
            Track.name.label("track_name"),
            Track.artist_name,
            Track.album_name,
            Stream.ms_played,
            Stream.source,
        )
        .join(Track, Track.id == Stream.track_id)
        .where(Stream.user_id == user_id)
        .order_by(Stream.played_at.desc())
    )
    if start_iso:
        stmt = stmt.where(Stream.played_at >= start_iso)
    if end_iso:
        stmt = stmt.where(Stream.played_at < end_iso)

    records = [dict(row._mapping) for row in session.execute(stmt).all()]
    return pd.DataFrame(records, columns=list(STREAM_COLUMNS))


def count_streams(session: Session, user_id: int) -> int:
    return (
        session.scalar(
            select(func.count()).select_from(Stream).where(Stream.user_id == user_id)
        )
        or 0
    )


def latest_played_at(session: Session, user_id: int) -> str | None:
    return session.scalar(
        select(func.max(Stream.played_at)).where(Stream.user_id == user_id)
    )


# -- import jobs ------------------------------------------------------------


def start_import(
    session: Session, user_id: int, filename: str | None
) -> ImportJob:
    job = ImportJob(user_id=user_id, filename=filename, status="running")
    session.add(job)
    session.flush()
    return job


def finish_import(
    session: Session,
    job: ImportJob,
    *,
    status: str,
    rows_read: int = 0,
    rows_prepared: int = 0,
    rows_written: int = 0,
    duplicates: int = 0,
    error: str | None = None,
) -> ImportJob:
    job.status = status
    job.rows_read = rows_read
    job.rows_prepared = rows_prepared
    job.rows_written = rows_written
    job.duplicates = duplicates
    job.error = error
    job.finished_at = utcnow()
    session.flush()
    return job
