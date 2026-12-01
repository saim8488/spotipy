"""Offline tests for throttled recently-played sync."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from hosted.crypto import TokenCipher
from hosted.db import init_db, make_engine, make_session_factory, session_scope
from hosted.models import SpotifyAccount
from hosted.repository import (
    get_or_create_user,
    load_refresh_token,
    load_streams_frame,
    save_refresh_token,
    upsert_streams,
)
from hosted.settings import Settings
from hosted.spotify_sync import (
    RECENTLY_PLAYED_URL,
    SyncError,
    fetch_recently_played,
    sync_recent_plays,
)

NOW = 1_700_000_000
OLD_TOKEN = "old-refresh-token"


def make_settings() -> Settings:
    return Settings(
        database_url="sqlite://",
        spotify_client_id="client-id",
        spotify_client_secret="client-secret",
        redirect_uri="https://app.example.com/callback",
        token_key="unused",
        session_secret="s" * 40,
    )


def token_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "access_token": "access-1",
        "expires_in": 3600,
        "token_type": "Bearer",
        "refresh_token": None,
    }
    payload.update(overrides)
    return payload


def item(
    uri: str = "spotify:track:a",
    played_at: str = "2023-11-14T22:00:00.000Z",
    *,
    name: str = "Song",
    artist: str = "Artist",
    album: str = "Album",
    duration_ms: int = 200_000,
) -> dict[str, object]:
    return {
        "played_at": played_at,
        "track": {
            "uri": uri,
            "name": name,
            "duration_ms": duration_ms,
            "album": {"name": album},
            "artists": [{"name": artist}],
        },
    }


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        payload: object = None,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}

    def json(self) -> object:
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeHTTP:
    def __init__(
        self,
        *,
        post_response: FakeResponse | None = None,
        get_response: FakeResponse | None = None,
    ) -> None:
        self.post_response = post_response or FakeResponse(200, token_payload())
        self.get_response = get_response or FakeResponse(200, {"items": []})
        self.posts: list[tuple[str, dict[str, object]]] = []
        self.gets: list[tuple[str, dict[str, object]]] = []

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        self.posts.append((url, kwargs))
        return self.post_response

    def get(self, url: str, **kwargs: object) -> FakeResponse:
        self.gets.append((url, kwargs))
        return self.get_response


class SyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = make_engine("sqlite://")
        init_db(self.engine)
        self.addCleanup(self.engine.dispose)
        self.factory = make_session_factory(self.engine)
        self.cipher = TokenCipher(TokenCipher.generate_key())
        self.settings = make_settings()
        with session_scope(self.factory) as session:
            self.user = get_or_create_user(session, "spotify-user")
            self.user_id = self.user.id
            save_refresh_token(session, self.user_id, self.cipher, OLD_TOKEN)

    def connect(self):
        return session_scope(self.factory)

    def test_sync_writes_api_rows_and_updates_the_timestamp(self) -> None:
        http = FakeHTTP(
            get_response=FakeResponse(200, {"items": [item()]})
        )
        with self.connect() as session:
            result = sync_recent_plays(
                session,
                self.user_id,
                self.settings,
                self.cipher,
                http_post=http,
                http_get=http,
                now=NOW,
            )
        self.assertEqual(result.status, "synced")
        self.assertEqual(result.rows_fetched, 1)
        self.assertEqual(result.rows_written, 1)
        self.assertEqual(result.duplicates, 0)

        with self.connect() as session:
            frame = load_streams_frame(session, self.user_id)
            self.assertEqual(len(frame), 1)
            self.assertEqual(frame.iloc[0]["source"], "api")
            self.assertEqual(frame.iloc[0]["played_at"], "2023-11-14T22:00:00Z")
            account = session.get(SpotifyAccount, self.user_id)
            self.assertEqual(
                account.last_synced_at.replace(tzinfo=timezone.utc).timestamp(), NOW
            )

    def test_second_sync_within_the_window_is_skipped(self) -> None:
        http = FakeHTTP(get_response=FakeResponse(200, {"items": [item()]}))
        with self.connect() as session:
            sync_recent_plays(
                session,
                self.user_id,
                self.settings,
                self.cipher,
                http_post=http,
                http_get=http,
                now=NOW,
            )
        calls_after_first = (len(http.posts), len(http.gets))
        with self.connect() as session:
            result = sync_recent_plays(
                session,
                self.user_id,
                self.settings,
                self.cipher,
                http_post=http,
                http_get=http,
                now=NOW + 60,
            )
        self.assertEqual(result.status, "skipped")
        self.assertEqual((len(http.posts), len(http.gets)), calls_after_first)

    def test_force_bypasses_the_throttle(self) -> None:
        http = FakeHTTP(get_response=FakeResponse(200, {"items": []}))
        with self.connect() as session:
            sync_recent_plays(
                session,
                self.user_id,
                self.settings,
                self.cipher,
                http_post=http,
                http_get=http,
                now=NOW,
            )
        with self.connect() as session:
            result = sync_recent_plays(
                session,
                self.user_id,
                self.settings,
                self.cipher,
                http_post=http,
                http_get=http,
                now=NOW + 60,
                force=True,
            )
        self.assertEqual(result.status, "synced")
        self.assertEqual(len(http.posts), 2)

    def test_naive_timestamps_from_sqlite_are_handled(self) -> None:
        with self.connect() as session:
            account = session.get(SpotifyAccount, self.user_id)
            account.last_synced_at = datetime.fromtimestamp(NOW - 30, timezone.utc)
        with self.connect() as session:
            result = sync_recent_plays(
                session,
                self.user_id,
                self.settings,
                self.cipher,
                now=NOW,
            )
        self.assertEqual(result.status, "skipped")

    def test_missing_token_asks_the_user_to_reconnect(self) -> None:
        with self.connect() as session:
            save_refresh_token(session, self.user_id, self.cipher, None)
        http = FakeHTTP()
        with self.connect() as session:
            result = sync_recent_plays(
                session,
                self.user_id,
                self.settings,
                self.cipher,
                http_post=http,
                http_get=http,
                now=NOW,
            )
        self.assertEqual(result.status, "reconnect")
        self.assertEqual(http.posts, [])

    def test_undecryptable_token_asks_to_reconnect(self) -> None:
        with self.connect() as session:
            session.get(SpotifyAccount, self.user_id).refresh_token = "not-encrypted"
        http = FakeHTTP()
        with self.connect() as session:
            result = sync_recent_plays(
                session,
                self.user_id,
                self.settings,
                self.cipher,
                http_post=http,
                http_get=http,
                now=NOW,
            )
        self.assertEqual(result.status, "reconnect")
        self.assertIn("Link Spotify again", result.error or "")
        self.assertEqual(http.posts, [])

    def test_rotated_refresh_token_is_stored_encrypted(self) -> None:
        http = FakeHTTP(
            post_response=FakeResponse(
                200, token_payload(refresh_token="new-refresh-token")
            ),
            get_response=FakeResponse(200, {"items": []}),
        )
        with self.connect() as session:
            sync_recent_plays(
                session,
                self.user_id,
                self.settings,
                self.cipher,
                http_post=http,
                http_get=http,
                now=NOW,
            )
        with self.connect() as session:
            self.assertEqual(
                load_refresh_token(session, self.user_id, self.cipher),
                "new-refresh-token",
            )
            account = session.get(SpotifyAccount, self.user_id)
            self.assertNotIn("new-refresh-token", account.refresh_token or "")

    def test_refresh_failure_is_reported_not_raised(self) -> None:
        http = FakeHTTP(
            post_response=FakeResponse(
                400, {"error": "invalid_grant", "error_description": "Expired"}
            )
        )
        with self.connect() as session:
            result = sync_recent_plays(
                session,
                self.user_id,
                self.settings,
                self.cipher,
                http_post=http,
                http_get=http,
                now=NOW,
            )
        self.assertEqual(result.status, "failed")
        self.assertIn("Expired", result.error or "")
        with self.connect() as session:
            account = session.get(SpotifyAccount, self.user_id)
            self.assertIsNone(account.last_synced_at)

    def test_api_failure_is_reported_with_retry_after(self) -> None:
        http = FakeHTTP(
            get_response=FakeResponse(
                429, {}, headers={"Retry-After": "120"}
            )
        )
        with self.connect() as session:
            result = sync_recent_plays(
                session,
                self.user_id,
                self.settings,
                self.cipher,
                http_post=http,
                http_get=http,
                now=NOW,
            )
        self.assertEqual(result.status, "failed")
        self.assertIn("429", result.error or "")
        self.assertIn("120", result.error or "")

    def test_bad_items_are_skipped(self) -> None:
        http = FakeHTTP(
            get_response=FakeResponse(
                200,
                {
                    "items": [
                        {"played_at": "2023-11-14T22:00:00Z", "track": {}},
                        {"track": item()["track"]},
                        item(),
                    ]
                },
            )
        )
        with self.connect() as session:
            result = sync_recent_plays(
                session,
                self.user_id,
                self.settings,
                self.cipher,
                http_post=http,
                http_get=http,
                now=NOW,
            )
        self.assertEqual(result.rows_fetched, 3)
        self.assertEqual(result.rows_written, 1)

    def test_existing_extended_row_is_not_downgraded(self) -> None:
        with self.connect() as session:
            upsert_streams(
                session,
                self.user_id,
                [
                    (
                        "2023-11-14T22:00:00Z",
                        "spotify:track:a",
                        "Song",
                        "Artist",
                        "Album",
                        234_000,
                        "extended_history",
                    )
                ],
            )
        http = FakeHTTP(get_response=FakeResponse(200, {"items": [item()]}))
        with self.connect() as session:
            result = sync_recent_plays(
                session,
                self.user_id,
                self.settings,
                self.cipher,
                http_post=http,
                http_get=http,
                now=NOW,
            )
        self.assertEqual(result.rows_written, 0)
        self.assertEqual(result.duplicates, 1)
        with self.connect() as session:
            frame = load_streams_frame(session, self.user_id)
            self.assertEqual(int(frame.iloc[0]["ms_played"]), 234_000)

    def test_request_uses_the_recently_played_endpoint(self) -> None:
        http = FakeHTTP(get_response=FakeResponse(200, {"items": []}))
        with self.connect() as session:
            sync_recent_plays(
                session,
                self.user_id,
                self.settings,
                self.cipher,
                http_post=http,
                http_get=http,
                now=NOW,
            )
        url, kwargs = http.gets[0]
        self.assertEqual(url, RECENTLY_PLAYED_URL)
        self.assertEqual(kwargs["params"], {"limit": 50})
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer access-1")


class FetchTests(unittest.TestCase):
    def test_limit_is_clamped(self) -> None:
        seen: list[dict[str, object]] = []

        class HTTP:
            def get(self, url: str, **kwargs: object) -> FakeResponse:
                seen.append(kwargs)
                return FakeResponse(200, {"items": []})

        fetch_recently_played("token", http=HTTP(), limit=500)
        self.assertEqual(seen[0]["params"], {"limit": 50})

    def test_unexpected_payload_raises(self) -> None:
        http = FakeHTTP(get_response=FakeResponse(200, {"items": "nope"}))
        with self.assertRaises(SyncError):
            fetch_recently_played("token", http=http)

    def test_failure_raises(self) -> None:
        http = FakeHTTP(get_response=FakeResponse(403, {}))
        with self.assertRaises(SyncError):
            fetch_recently_played("token", http=http)

    def test_requires_a_token(self) -> None:
        with self.assertRaises(ValueError):
            fetch_recently_played("", http=FakeHTTP())


if __name__ == "__main__":
    unittest.main()
