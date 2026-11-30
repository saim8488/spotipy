"""Offline tests for hosted configuration and token encryption."""

from __future__ import annotations

import unittest

from hosted.crypto import TokenCipher, TokenDecryptionError
from hosted.settings import Settings, SettingsError


def valid_env(**overrides: str) -> dict[str, str]:
    env = {
        "DATABASE_URL": "postgresql://app:secret@db.example.com:5432/spotipy",
        "SPOTIFY_CLIENT_ID": "client-id-1234",
        "SPOTIFY_CLIENT_SECRET": "client-secret",
        "SPOTIFY_REDIRECT_URI": "https://app.example.com/callback",
        "TOKEN_ENCRYPTION_KEY": TokenCipher.generate_key(),
        "SESSION_SECRET": "s" * 40,
    }
    env.update(overrides)
    return env


class SettingsTests(unittest.TestCase):
    def test_missing_variables_are_listed_without_values(self) -> None:
        env = valid_env()
        env["DATABASE_URL"] = ""
        env["SESSION_SECRET"] = "   "
        with self.assertRaises(SettingsError) as caught:
            Settings.from_env(env)
        message = str(caught.exception)
        self.assertIn("DATABASE_URL", message)
        self.assertIn("SESSION_SECRET", message)
        self.assertNotIn("client-secret", message)

    def test_valid_configuration(self) -> None:
        settings = Settings.from_env(valid_env())
        self.assertEqual(settings.spotify_client_id, "client-id-1234")
        self.assertEqual(settings.redirect_uri, "https://app.example.com/callback")
        self.assertTrue(settings.cookie_secure)
        self.assertEqual(settings.session_ttl_seconds, 60 * 60 * 24 * 30)

    def test_redacted_hides_database_password(self) -> None:
        view = Settings.from_env(valid_env()).redacted()
        self.assertNotIn("secret", str(view["database_url"]))
        self.assertIn("app:***@", str(view["database_url"]))
        self.assertNotIn("client_secret", view)

    def test_rejects_insecure_remote_redirect(self) -> None:
        with self.assertRaises(SettingsError):
            Settings.from_env(
                valid_env(SPOTIFY_REDIRECT_URI="http://app.example.com/callback")
            )

    def test_allows_loopback_http_for_development(self) -> None:
        settings = Settings.from_env(
            valid_env(SPOTIFY_REDIRECT_URI="http://127.0.0.1:8888/callback")
        )
        self.assertEqual(settings.redirect_uri, "http://127.0.0.1:8888/callback")
        self.assertFalse(settings.cookie_secure)

    def test_rejects_bad_database_scheme(self) -> None:
        with self.assertRaises(SettingsError):
            Settings.from_env(valid_env(DATABASE_URL="mysql://example"))

    def test_rejects_short_session_secret(self) -> None:
        with self.assertRaises(SettingsError):
            Settings.from_env(valid_env(SESSION_SECRET="short"))

    def test_rejects_short_session_ttl(self) -> None:
        with self.assertRaises(SettingsError):
            Settings.from_env(valid_env(SESSION_TTL_SECONDS="5"))


class TokenCipherTests(unittest.TestCase):
    def test_round_trip(self) -> None:
        cipher = TokenCipher(TokenCipher.generate_key())
        encrypted = cipher.encrypt("refresh-token-value")
        self.assertIsNotNone(encrypted)
        self.assertNotIn("refresh-token-value", encrypted or "")
        self.assertEqual(cipher.decrypt(encrypted), "refresh-token-value")

    def test_blank_values_pass_through(self) -> None:
        cipher = TokenCipher(TokenCipher.generate_key())
        self.assertIsNone(cipher.encrypt(None))
        self.assertIsNone(cipher.encrypt(""))
        self.assertIsNone(cipher.decrypt(None))
        self.assertIsNone(cipher.decrypt(""))

    def test_wrong_key_raises_clear_error(self) -> None:
        first = TokenCipher(TokenCipher.generate_key())
        second = TokenCipher(TokenCipher.generate_key())
        encrypted = first.encrypt("token")
        with self.assertRaises(TokenDecryptionError):
            second.decrypt(encrypted)

    def test_rejects_invalid_key(self) -> None:
        with self.assertRaises(ValueError):
            TokenCipher("not-a-fernet-key")


if __name__ == "__main__":
    unittest.main()
