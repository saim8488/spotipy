"""Symmetric encryption for third-party refresh tokens at rest."""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken


class TokenDecryptionError(RuntimeError):
    """Raised when a stored token cannot be decrypted with the current key."""


class TokenCipher:
    """Encrypt and decrypt refresh tokens with a Fernet key.

    The key must come from the environment (``TOKEN_ENCRYPTION_KEY``). Rotating
    the key invalidates existing stored tokens, so users would need to reconnect.
    """

    def __init__(self, key: str | bytes) -> None:
        raw = key.encode("utf-8") if isinstance(key, str) else key
        try:
            self._fernet = Fernet(raw)
        except (ValueError, TypeError) as exc:
            raise ValueError(
                "TOKEN_ENCRYPTION_KEY is not a valid Fernet key. "
                "Generate one with TokenCipher.generate_key()."
            ) from exc

    @staticmethod
    def generate_key() -> str:
        """Return a new URL-safe base64 key suitable for the environment."""
        return Fernet.generate_key().decode("ascii")

    def encrypt(self, plaintext: str | None) -> str | None:
        """Encrypt a non-empty string; ``None`` and blanks pass through."""
        if plaintext is None:
            return None
        text = str(plaintext)
        if not text:
            return None
        return self._fernet.encrypt(text.encode("utf-8")).decode("ascii")

    def decrypt(self, token: str | None) -> str | None:
        """Decrypt a stored token, raising a clear error on key mismatch."""
        if token is None:
            return None
        text = str(token)
        if not text:
            return None
        try:
            return self._fernet.decrypt(text.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError, TypeError) as exc:
            raise TokenDecryptionError(
                "Stored token could not be decrypted. The encryption key may have "
                "changed; the user needs to connect Spotify again."
            ) from exc
