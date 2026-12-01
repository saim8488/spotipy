"""Offline tests for signed sessions and the Spotify OAuth helpers."""

from __future__ import annotations

import base64
import hashlib
import unittest
from urllib.parse import parse_qs, urlparse

from hosted.oauth import (
    AUTHORIZE_URL,
    DEFAULT_SCOPES,
    PROFILE_URL,
    TOKEN_URL,
    OAuthError,
    Profile,
    build_authorize_url,
    exchange_code,
    fetch_profile,
    generate_pkce,
    refresh_tokens,
)
from hosted.sessions import (
    create_oauth_state,
    create_session,
    create_state,
    read_oauth_state,
    read_session,
    read_state,
    safe_next_path,
    sign,
    verify,
)
from hosted.settings import Settings

SECRET = "s" * 40


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "database_url": "sqlite://",
        "spotify_client_id": "client-id",
        "spotify_client_secret": "client-secret",
        "redirect_uri": "https://app.example.com/callback",
        "token_key": "unused-here",
        "session_secret": SECRET,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


class FakeResponse:
    def __init__(self, status_code: int = 200, payload: object = None) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = "" if payload is None else str(payload)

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
        self.post_response = post_response or FakeResponse(200, {})
        self.get_response = get_response or FakeResponse(200, {})
        self.posts: list[tuple[str, dict[str, object]]] = []
        self.gets: list[tuple[str, dict[str, object]]] = []

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        self.posts.append((url, kwargs))
        return self.post_response

    def get(self, url: str, **kwargs: object) -> FakeResponse:
        self.gets.append((url, kwargs))
        return self.get_response


class SessionTests(unittest.TestCase):
    def test_round_trip(self) -> None:
        token = create_session(42, SECRET, ttl_seconds=3600, now=1_700_000_000)
        self.assertEqual(read_session(token, SECRET, now=1_700_000_100), 42)

    def test_payload_is_readable_but_contains_no_secret(self) -> None:
        token = create_session(7, SECRET, ttl_seconds=60, now=1_700_000_000)
        encoded = token.split(".")[1]
        decoded = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        self.assertIn(b'"uid":7', decoded)

    def test_expired_session_is_rejected(self) -> None:
        token = create_session(42, SECRET, ttl_seconds=60, now=1_700_000_000)
        self.assertIsNone(read_session(token, SECRET, now=1_700_000_060))

    def test_wrong_secret_is_rejected(self) -> None:
        token = create_session(42, SECRET, ttl_seconds=60, now=1_700_000_000)
        self.assertIsNone(read_session(token, "x" * 40, now=1_700_000_000))

    def test_tampered_payload_is_rejected(self) -> None:
        token = create_session(42, SECRET, ttl_seconds=60, now=1_700_000_000)
        version, payload, signature = token.split(".")
        forged = sign({"uid": 1, "exp": 9_999_999_999, "iat": 1}, SECRET)
        forged_payload = forged.split(".")[1]
        tampered = f"{version}.{forged_payload}.{signature}"
        self.assertIsNone(read_session(tampered, SECRET, now=1_700_000_000))

    def test_malformed_tokens_are_rejected(self) -> None:
        for token in (None, "", "garbage", "v1.only", "v2.a.b", "v1..", "v1.a.b"):
            with self.subTest(token=token):
                self.assertIsNone(read_session(token, SECRET))

    def test_payload_must_hold_a_positive_integer_id(self) -> None:
        for uid in (0, -1, "42", None):
            with self.subTest(uid=uid):
                token = sign({"uid": uid, "exp": 9_999_999_999}, SECRET)
                self.assertIsNone(read_session(token, SECRET))

    def test_expiry_must_be_an_integer_claim(self) -> None:
        token = sign({"uid": 1}, SECRET)
        self.assertIsNone(read_session(token, SECRET))
        token = sign({"uid": 1, "exp": "never"}, SECRET)
        self.assertIsNone(read_session(token, SECRET))

    def test_create_session_validates_arguments(self) -> None:
        with self.assertRaises(ValueError):
            create_session(0, SECRET, ttl_seconds=60)
        with self.assertRaises(ValueError):
            create_session(1, SECRET, ttl_seconds=0)
        with self.assertRaises(ValueError):
            create_session(1, "", ttl_seconds=60)

    def test_verify_returns_none_when_secret_is_empty(self) -> None:
        token = create_session(1, SECRET, ttl_seconds=60)
        self.assertIsNone(verify(token, ""))

    def test_state_round_trip_keeps_local_next_path(self) -> None:
        state = create_state(SECRET, next_path="/history", now=1_700_000_000)
        payload = read_state(state, SECRET, now=1_700_000_010)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["next"], "/history")
        self.assertTrue(payload["nonce"])

    def test_state_rejects_offsite_next_path(self) -> None:
        for value in (
            "https://evil.example",
            "//evil.example",
            "/\\evil.example",
            "history",
            "/ok\r\nSet-Cookie: x=y",
        ):
            with self.subTest(value=value):
                state = create_state(SECRET, next_path=value, now=1_700_000_000)
                payload = read_state(state, SECRET, now=1_700_000_010)
                self.assertEqual(payload["next"], "/")

    def test_expired_state_is_rejected(self) -> None:
        state = create_state(SECRET, ttl_seconds=60, now=1_700_000_000)
        self.assertIsNone(read_state(state, SECRET, now=1_700_000_061))

    def test_state_without_nonce_is_rejected(self) -> None:
        token = sign({"next": "/", "exp": 9_999_999_999}, SECRET)
        self.assertIsNone(read_state(token, SECRET))

    def test_safe_next_path_defaults(self) -> None:
        self.assertEqual(safe_next_path(None), "/")
        self.assertEqual(safe_next_path(""), "/")
        self.assertEqual(safe_next_path("/app?x=1"), "/app?x=1")


class OAuthStateTests(unittest.TestCase):
    def test_state_carries_the_pkce_verifier(self) -> None:
        state = create_oauth_state(
            SECRET, code_verifier="verifier-value", now=1_700_000_000
        )
        parsed = read_oauth_state(state, SECRET, now=1_700_000_010)
        self.assertEqual(parsed, ("verifier-value", "/"))

    def test_state_keeps_a_local_next_path(self) -> None:
        state = create_oauth_state(
            SECRET,
            code_verifier="v",
            next_path="/history",
            now=1_700_000_000,
        )
        self.assertEqual(
            read_oauth_state(state, SECRET, now=1_700_000_010)[1], "/history"
        )

    def test_expired_state_is_rejected(self) -> None:
        state = create_oauth_state(
            SECRET, code_verifier="v", ttl_seconds=60, now=1_700_000_000
        )
        self.assertIsNone(read_oauth_state(state, SECRET, now=1_700_000_061))

    def test_wrong_secret_state_is_rejected(self) -> None:
        state = create_oauth_state(SECRET, code_verifier="v", now=1_700_000_000)
        self.assertIsNone(read_oauth_state(state, "x" * 40, now=1_700_000_000))

    def test_state_without_a_verifier_is_rejected(self) -> None:
        token = sign(
            {"nonce": "n", "next": "/", "exp": 9_999_999_999}, SECRET
        )
        self.assertIsNone(read_oauth_state(token, SECRET))

    def test_empty_verifier_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            create_oauth_state(SECRET, code_verifier="")


class PkceTests(unittest.TestCase):
    def test_challenge_matches_verifier(self) -> None:
        verifier, challenge = generate_pkce()
        self.assertTrue(43 <= len(verifier) <= 128)
        expected = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        self.assertEqual(challenge, expected)
        self.assertNotIn("=", challenge)

    def test_verifiers_are_unique(self) -> None:
        first, _ = generate_pkce()
        second, _ = generate_pkce()
        self.assertNotEqual(first, second)


class AuthorizeUrlTests(unittest.TestCase):
    def test_contains_every_required_parameter(self) -> None:
        url = build_authorize_url(
            make_settings(), state="state-value", code_challenge="challenge-value"
        )
        self.assertTrue(url.startswith(AUTHORIZE_URL + "?"))
        parsed = parse_qs(urlparse(url).query)
        self.assertEqual(parsed["response_type"], ["code"])
        self.assertEqual(parsed["client_id"], ["client-id"])
        self.assertEqual(parsed["redirect_uri"], ["https://app.example.com/callback"])
        self.assertEqual(parsed["state"], ["state-value"])
        self.assertEqual(parsed["code_challenge"], ["challenge-value"])
        self.assertEqual(parsed["code_challenge_method"], ["S256"])
        self.assertEqual(parsed["scope"], [" ".join(DEFAULT_SCOPES)])
        self.assertEqual(parsed["show_dialog"], ["false"])

    def test_can_request_the_consent_screen_again(self) -> None:
        url = build_authorize_url(
            make_settings(), state="s", code_challenge="c", show_dialog=True
        )
        self.assertEqual(parse_qs(urlparse(url).query)["show_dialog"], ["true"])

    def test_rejects_missing_state_or_challenge(self) -> None:
        with self.assertRaises(ValueError):
            build_authorize_url(make_settings(), state="", code_challenge="c")
        with self.assertRaises(ValueError):
            build_authorize_url(make_settings(), state="s", code_challenge="")


class ExchangeTests(unittest.TestCase):
    def payload(self, **overrides: object) -> dict[str, object]:
        base: dict[str, object] = {
            "access_token": "access-1",
            "refresh_token": "refresh-1",
            "expires_in": 3600,
            "token_type": "Bearer",
            "scope": "user-read-recently-played",
        }
        base.update(overrides)
        return base

    def test_exchange_posts_the_verifier_and_parses_tokens(self) -> None:
        http = FakeHTTP(post_response=FakeResponse(200, self.payload()))
        tokens = exchange_code(
            make_settings(),
            code="auth-code",
            code_verifier="verifier",
            http=http,
            now=1_700_000_000,
        )
        self.assertEqual(tokens.access_token, "access-1")
        self.assertEqual(tokens.refresh_token, "refresh-1")
        self.assertEqual(tokens.expires_at, 1_700_003_600)
        self.assertEqual(tokens.token_type, "Bearer")
        self.assertEqual(tokens.scope, "user-read-recently-played")

        url, kwargs = http.posts[0]
        self.assertEqual(url, TOKEN_URL)
        data = kwargs["data"]
        self.assertEqual(data["grant_type"], "authorization_code")
        self.assertEqual(data["code"], "auth-code")
        self.assertEqual(data["code_verifier"], "verifier")
        self.assertEqual(data["redirect_uri"], "https://app.example.com/callback")
        self.assertEqual(data["client_id"], "client-id")
        self.assertEqual(data["client_secret"], "client-secret")

    def test_failed_exchange_includes_spotify_description(self) -> None:
        http = FakeHTTP(
            post_response=FakeResponse(
                400, {"error": "invalid_grant", "error_description": "Invalid code"}
            )
        )
        with self.assertRaises(OAuthError) as caught:
            exchange_code(
                make_settings(), code="bad", code_verifier="v", http=http
            )
        self.assertIn("Invalid code", str(caught.exception))
        self.assertIn("400", str(caught.exception))

    def test_failed_exchange_without_json_is_still_clear(self) -> None:
        http = FakeHTTP(post_response=FakeResponse(503, None))
        with self.assertRaises(OAuthError) as caught:
            exchange_code(
                make_settings(), code="x", code_verifier="v", http=http
            )
        self.assertIn("503", str(caught.exception))

    def test_missing_access_token_is_an_error(self) -> None:
        http = FakeHTTP(
            post_response=FakeResponse(200, self.payload(access_token=""))
        )
        with self.assertRaises(OAuthError):
            exchange_code(
                make_settings(), code="x", code_verifier="v", http=http
            )

    def test_expires_in_falls_back_to_an_hour(self) -> None:
        http = FakeHTTP(
            post_response=FakeResponse(
                200, self.payload(expires_in="not-a-number")
            )
        )
        tokens = exchange_code(
            make_settings(), code="x", code_verifier="v", http=http, now=100
        )
        self.assertEqual(tokens.expires_at, 3700)

    def test_exchange_requires_code_and_verifier(self) -> None:
        with self.assertRaises(ValueError):
            exchange_code(make_settings(), code="", code_verifier="v")
        with self.assertRaises(ValueError):
            exchange_code(make_settings(), code="c", code_verifier="")

    def test_refresh_returns_tokens_and_keeps_refresh_token_optional(self) -> None:
        http = FakeHTTP(
            post_response=FakeResponse(200, self.payload(refresh_token=None))
        )
        tokens = refresh_tokens(
            make_settings(), refresh_token="refresh-old", http=http, now=10
        )
        self.assertIsNone(tokens.refresh_token)
        url, kwargs = http.posts[0]
        self.assertEqual(url, TOKEN_URL)
        self.assertEqual(kwargs["data"]["grant_type"], "refresh_token")
        self.assertEqual(kwargs["data"]["refresh_token"], "refresh-old")

    def test_failed_refresh_raises(self) -> None:
        http = FakeHTTP(
            post_response=FakeResponse(
                400, {"error": "invalid_grant", "error_description": "Refresh expired"}
            )
        )
        with self.assertRaises(OAuthError) as caught:
            refresh_tokens(
                make_settings(), refresh_token="dead", http=http
            )
        self.assertIn("Refresh expired", str(caught.exception))

    def test_refresh_requires_a_token(self) -> None:
        with self.assertRaises(ValueError):
            refresh_tokens(make_settings(), refresh_token="")


class ProfileTests(unittest.TestCase):
    def test_parses_profile_and_avatar(self) -> None:
        http = FakeHTTP(
            get_response=FakeResponse(
                200,
                {
                    "id": "spotify-user",
                    "display_name": "Listener",
                    "email": "listener@example.com",
                    "images": [{"url": "https://img/large"}, {"url": "https://img/small"}],
                },
            )
        )
        profile = fetch_profile("access-1", http=http)
        self.assertEqual(
            profile,
            Profile(
                spotify_user_id="spotify-user",
                display_name="Listener",
                email="listener@example.com",
                avatar_url="https://img/large",
            ),
        )
        url, kwargs = http.gets[0]
        self.assertEqual(url, PROFILE_URL)
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer access-1")

    def test_missing_optional_fields_become_none(self) -> None:
        http = FakeHTTP(
            get_response=FakeResponse(
                200, {"id": "u", "display_name": "", "images": []}
            )
        )
        profile = fetch_profile("access-1", http=http)
        self.assertIsNone(profile.display_name)
        self.assertIsNone(profile.email)
        self.assertIsNone(profile.avatar_url)

    def test_missing_id_is_an_error(self) -> None:
        http = FakeHTTP(get_response=FakeResponse(200, {"display_name": "x"}))
        with self.assertRaises(OAuthError):
            fetch_profile("access-1", http=http)

    def test_profile_http_error_raises(self) -> None:
        http = FakeHTTP(
            get_response=FakeResponse(
                401, {"error": {"status": 401, "message": "The access token expired"}}
            )
        )
        with self.assertRaises(OAuthError) as caught:
            fetch_profile("expired", http=http)
        self.assertIn("401", str(caught.exception))

    def test_profile_requires_an_access_token(self) -> None:
        with self.assertRaises(ValueError):
            fetch_profile("")


if __name__ == "__main__":
    unittest.main()
