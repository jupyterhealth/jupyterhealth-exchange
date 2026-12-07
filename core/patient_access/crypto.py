"""Secrets at rest: Fernet over the hospital's token, the PKCE verifier and the pull's key.

A list of keys so they can rotate: the first encrypts, any decrypts (MultiFernet). To rotate,
prepend a new key, keep the old one until in-flight attempts and pulls have drained, then drop
it. A finished pull keeps nothing encrypted.
"""

from __future__ import annotations

from collections.abc import Sequence

from cryptography.fernet import Fernet, MultiFernet


class ConfigError(Exception):
    """A deploy-time setting JHE cannot start the pull with. Safe to log."""


class Crypto:
    def __init__(self, keys: Sequence[str]) -> None:
        if not keys:
            raise ConfigError("PATIENT_ACCESS_ENCRYPTION_KEYS is empty")
        try:
            self._fernet = MultiFernet([Fernet(k.encode()) for k in keys])
        except (TypeError, ValueError) as e:
            raise ConfigError(f"PATIENT_ACCESS_ENCRYPTION_KEYS: {e}") from None

    def encrypt(self, value: str) -> str:
        return self._fernet.encrypt(value.encode()).decode()

    def decrypt(self, token: str) -> str:
        return self._fernet.decrypt(token.encode()).decode()
