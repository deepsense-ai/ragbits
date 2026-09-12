"""At-rest encryption of a memory's text — the one field of a memory row that is content.

A memory is a durable fact about a person, kept indefinitely and read into every one of their
turns, so its text is never written to the database as plaintext. The seam mirrors
``rb2.history.memory_journal.PayloadCipher``: bytes in, bytes out, the scope named so an
implementation can derive a per-user key; the store never sees key material.

Shipped implementations:

- :class:`FernetMemoryCipher` — symmetric, from one Fernet key (``RAGBITS_MEMORY_KEY`` for the
  zero-config path). Rotating the key makes every stored memory unreadable: treat rotation as a
  wipe until a re-encryption path exists.
- :class:`NoMemoryCipher` — **only** for a database whose every record is already encrypted by
  a value codec (ADR 0082). It must be named in code; nothing defaults to it, which is what keeps
  the boot guarantee: memory enabled with no cipher configured refuses to start.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from cryptography.fernet import Fernet, InvalidToken


class MemoryCipherError(ValueError):
    """A stored memory could not be decrypted — a rotated key, or a row written under another."""


@runtime_checkable
class MemoryCipher(Protocol):
    """Encrypts one memory's text for the ``(tenant, user)`` that owns it."""

    def encrypt(self, data: bytes, *, tenant_id: str, user_id: str) -> bytes: ...

    def decrypt(self, data: bytes, *, tenant_id: str, user_id: str) -> bytes: ...


class FernetMemoryCipher:
    """Fernet (AES-128-CBC + HMAC) under one key for every memory of the server.

    The owner scope is bound into the token as associated data by prefixing it to the plaintext
    and checking it on the way out, so a ciphertext copied between two users' rows fails to
    decrypt rather than surfacing under the wrong owner.
    """

    def __init__(self, key: str | bytes) -> None:
        self._fernet = Fernet(key if isinstance(key, bytes) else key.encode("ascii"))

    @staticmethod
    def _scope(tenant_id: str, user_id: str) -> bytes:
        return f"{tenant_id}\x00{user_id}\x00".encode()

    def encrypt(self, data: bytes, *, tenant_id: str, user_id: str) -> bytes:
        return self._fernet.encrypt(self._scope(tenant_id, user_id) + bytes(data))

    def decrypt(self, data: bytes, *, tenant_id: str, user_id: str) -> bytes:
        try:
            plaintext = self._fernet.decrypt(bytes(data))
        except InvalidToken:
            raise MemoryCipherError("memory could not be decrypted with the configured key") from None
        scope = self._scope(tenant_id, user_id)
        if not plaintext.startswith(scope):
            raise MemoryCipherError("memory ciphertext belongs to another owner")
        return plaintext[len(scope) :]


class NoMemoryCipher:
    """Stores the text as-is. Legitimate in exactly one case: the database itself encrypts every
    record through a value codec (ADR 0082), so a second layer would be redundant. Naming it is the
    application's explicit statement of that; there is no implicit path to it."""

    def encrypt(self, data: bytes, *, tenant_id: str, user_id: str) -> bytes:
        return bytes(data)

    def decrypt(self, data: bytes, *, tenant_id: str, user_id: str) -> bytes:
        return bytes(data)


__all__ = ["FernetMemoryCipher", "MemoryCipher", "MemoryCipherError", "NoMemoryCipher"]
